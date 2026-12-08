"""Per-principal credential bindings (ADR-043): configuration, precedence and reading."""

import os
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from cardea.service.credentials import Chosen, Credentials, Identity, purposes
from cardea.service.database import Fault
from cardea.service.models import CredentialsConfig, ServiceConfig

# Obviously fake values: no real key is ever used.
KEYS = {
    "owner-a-api": "fake-owner-a-api-key",
    "owner-b-api": "fake-owner-b-api-key",
    "team-api": "fake-team-api-key",
}


def secret_file(directory: Path, name: str, value: str) -> Path:
    path = directory / name
    path.write_text(value + "\n")
    path.chmod(0o600)
    return path


def config(directory: Path, bindings: list[dict[str, Any]]) -> CredentialsConfig:
    secrets: dict[str, Any] = {
        "owner-a-api": {"file": str(secret_file(directory, "owner-a", KEYS["owner-a-api"]))},
        "owner-b-api": {"file": str(secret_file(directory, "owner-b", KEYS["owner-b-api"]))},
        "team-api": {"file": str(secret_file(directory, "team", KEYS["team-api"]))},
        "gh-reviewer": {"name": "github-reviewer"},
        "gh-author": {"name": "github-author"},
    }
    return CredentialsConfig.model_validate({"secrets": secrets, "bindings": bindings})


MODEL = "model:anthropic"
DEV = Identity(
    agent="cardea.dev.0", supervisor="owner-a", namespace="prod", group="cardea", pool="cardea.dev"
)


def test_the_most_specific_binding_wins(tmp_path: Path) -> None:
    bindings: list[dict[str, Any]] = [
        {"purpose": MODEL, "default": True, "secret": "team-api"},
        {"purpose": MODEL, "namespace": "prod", "secret": "team-api"},
        {"purpose": MODEL, "supervisor": "owner-a", "secret": "owner-a-api"},
        {"purpose": MODEL, "group": "cardea", "namespace": "prod", "secret": "team-api"},
        {"purpose": MODEL, "pool": "cardea.dev", "namespace": "prod", "secret": "owner-a-api"},
        {"purpose": MODEL, "agent": "cardea.dev.0", "secret": "team-api"},
    ]
    credentials = Credentials(config(tmp_path, bindings))
    chosen = credentials.choose(DEV, MODEL)
    assert chosen == Chosen(MODEL, "team-api", "agent")
    # Each level applies when nothing narrower matches, in the ADR's order.
    for level in ("agent", "pool", "group", "supervisor", "namespace", "default"):
        credentials = Credentials(
            config(tmp_path, [b for b in bindings if _level(b) <= _rank(level)])
        )
        found = credentials.choose(DEV, MODEL)
        assert found is not None and found.selector == level


def _rank(level: str) -> int:
    return ("default", "namespace", "supervisor", "group", "pool", "agent").index(level)


def _level(binding: dict[str, Any]) -> int:
    for selector in ("agent", "pool", "group", "supervisor", "namespace", "default"):
        if selector in binding:
            return _rank(selector)
    raise AssertionError(binding)


def test_a_binding_applies_only_to_the_principals_it_names(tmp_path: Path) -> None:
    credentials = Credentials(
        config(
            tmp_path,
            [
                {"purpose": MODEL, "pool": "cardea.dev", "namespace": "prod", "secret": "team-api"},
                {"purpose": MODEL, "supervisor": "owner-a", "secret": "owner-a-api"},
            ],
        )
    )
    other_pool = Identity("cardea.ops.0", "owner-b", "prod", "cardea", "cardea.ops")
    assert credentials.choose(other_pool, MODEL) is None
    # A supervisor binding reaches runs outside any group too.
    loose = Identity("assistant", "owner-a", "prod")
    chosen = credentials.choose(loose, MODEL)
    assert chosen is not None and chosen.secret == "owner-a-api"
    # A purpose with no binding resolves to nothing, whatever binds other purposes.
    assert credentials.choose(loose, "email") is None


def test_review_asks_for_its_own_binding_before_the_author_one(tmp_path: Path) -> None:
    credentials = Credentials(
        config(
            tmp_path,
            [
                {"purpose": "vcs", "default": True, "secret": "gh-author"},
                {
                    "purpose": "vcs:review",
                    "group": "cardea",
                    "namespace": "prod",
                    "secret": "gh-reviewer",
                },
            ],
        )
    )
    assert purposes("vcs:review") == ("vcs:review", "vcs")
    assert purposes("vcs") == ("vcs",)
    review = credentials.choose(DEV, *purposes("vcs:review"))
    author = credentials.choose(DEV, *purposes("vcs"))
    assert review is not None and review.secret == "gh-reviewer"
    assert author is not None and author.secret == "gh-author"
    # Without a review binding the author's applies; a worker gets the profile's name.
    only_author = Credentials(
        config(tmp_path, [{"purpose": "vcs", "default": True, "secret": "gh-author"}])
    )
    fallback = only_author.choose(DEV, *purposes("vcs:review"))
    assert fallback is not None and fallback.purpose == "vcs"
    assert only_author.operation_credential(fallback) == "github-author"
    assert only_author.operation_credential(None) is None


@pytest.mark.parametrize(
    "bindings",
    [
        # Two selectors, or none.
        [
            {
                "purpose": MODEL,
                "pool": "cardea.dev",
                "group": "cardea",
                "namespace": "prod",
                "secret": "team-api",
            }
        ],
        # A group or pool names its namespace; the other selectors take none.
        [{"purpose": MODEL, "group": "cardea", "secret": "team-api"}],
        [{"purpose": MODEL, "pool": "cardea.dev", "secret": "team-api"}],
        [{"purpose": MODEL, "supervisor": "owner-a", "namespace": "prod", "secret": "team-api"}],
        [{"purpose": MODEL, "default": True, "namespace": "prod", "secret": "team-api"}],
        [{"purpose": MODEL, "secret": "team-api"}],
        # An unknown secret, purpose or malformed selector.
        [{"purpose": MODEL, "default": True, "secret": "nope"}],
        [{"purpose": "model:other", "default": True, "secret": "team-api"}],
        [{"purpose": MODEL, "pool": "no-dot", "namespace": "prod", "secret": "team-api"}],
        # A confined worker reads profile credentials, never kernel files; the kernel reads
        # files, never profile credentials.
        [{"purpose": "vcs", "default": True, "secret": "team-api"}],
        [{"purpose": MODEL, "default": True, "secret": "gh-author"}],
        # The same selector twice for one purpose is ambiguous.
        [
            {"purpose": MODEL, "group": "cardea", "namespace": "prod", "secret": "team-api"},
            {"purpose": MODEL, "group": "cardea", "namespace": "prod", "secret": "owner-b-api"},
        ],
    ],
)
def test_malformed_bindings_are_refused_at_start(
    tmp_path: Path, bindings: list[dict[str, Any]]
) -> None:
    with pytest.raises(ValidationError):
        config(tmp_path, bindings)


def test_secret_files_must_be_private_files_of_the_service(tmp_path: Path) -> None:
    credentials = Credentials(
        config(tmp_path, [{"purpose": MODEL, "default": True, "secret": "team-api"}])
    )
    credentials.check()
    (tmp_path / "team").chmod(0o644)
    with pytest.raises(Fault) as unsafe:
        credentials.check()
    assert unsafe.value.code == "credential_unavailable"
    with pytest.raises(Fault):
        credentials.read("team-api")
    (tmp_path / "team").chmod(0o600)
    (tmp_path / "team-link").symlink_to(tmp_path / "team")
    linked = CredentialsConfig.model_validate(
        {"secrets": {"linked": {"file": str(tmp_path / "team-link")}}}
    )
    with pytest.raises(Fault):
        Credentials(linked).check()


def test_reading_returns_the_value_for_one_call_and_never_shows_it(tmp_path: Path) -> None:
    credentials = Credentials(
        config(tmp_path, [{"purpose": MODEL, "default": True, "secret": "owner-b-api"}])
    )
    material = credentials.read("owner-b-api")
    assert (material.value, material.kind) == (KEYS["owner-b-api"], "api_key")
    assert KEYS["owner-b-api"] not in repr(material)
    # Rotating a key is one file; the next call sees it.
    secret_file(tmp_path, "owner-b", "fake-rotated")
    assert credentials.read("owner-b-api").value == "fake-rotated"
    # A worker-profile credential is never read by the kernel.
    with pytest.raises(Fault) as refused:
        credentials.read("gh-author")
    assert refused.value.code == "credential_unavailable"
    secret_file(tmp_path, "owner-b", "")
    with pytest.raises(Fault):
        credentials.read("owner-b-api")
    assert os.path.exists(tmp_path / "owner-b")


@pytest.mark.parametrize(
    "subscription", [{"kind": "oauth_token"}, {"file": "/f", "kind": "oauth_token"}]
)
def test_a_subscription_token_is_refused_as_a_secret_with_the_reason(
    tmp_path: Path, subscription: dict[str, str]
) -> None:
    """Anthropic's terms bar intermediating Claude.ai credentials: the kernel never reads or
    injects a subscription token, so none can be a secret, bound or not."""
    for bindings in ([], [{"purpose": MODEL, "default": True, "secret": "claude"}]):
        with pytest.raises(ValidationError) as refused:
            CredentialsConfig.model_validate(
                {"secrets": {"claude": subscription}, "bindings": bindings}
            )
        message = str(refused.value)
        assert "Secret claude is a subscription (OAuth) token" in message
        assert "legal-and-compliance" in message and "pass-through" in message
    # An API key bound to the model is what the kernel may inject.
    config(tmp_path, [{"purpose": MODEL, "default": True, "secret": "owner-b-api"}])


def test_the_service_configuration_checks_bindings_against_upstreams() -> None:
    base: dict[str, Any] = {
        "data_dir": "/var/lib/cardea",
        "spiffe_socket": "unix:///run/spire/agent.sock",
        "trust_domain": "cardea.internal",
        "runtime_spiffe_id": "spiffe://cardea.internal/runtime/kernel",
        "credentials": {
            "secrets": {"notes-key": {"file": "/etc/cardea/credentials/notes"}},
            "bindings": [{"purpose": "http:notes", "default": True, "secret": "notes-key"}],
        },
    }
    with pytest.raises(ValidationError, match="names no egress upstream"):
        ServiceConfig.model_validate(base)
    ServiceConfig.model_validate(
        {**base, "egress": {"upstreams": {"notes": {"base_url": "https://notes.example.org/api"}}}}
    )
    # An upstream with a plaintext URL, or a header that sets the destination, is refused.
    for bad in (
        {"base_url": "http://notes.example.org"},
        {"base_url": "https://notes.example.org", "header": "Host"},
        {"base_url": "https://notes.example.org", "value": "Bearer fixed"},
        {"base_url": "https://u:p@notes.example.org"},
    ):
        with pytest.raises(ValidationError):
            ServiceConfig.model_validate({**base, "egress": {"upstreams": {"notes": bad}}})


def test_installed_operations_declare_the_purpose_of_their_key() -> None:
    from cardea_email_ops import descriptors as email_descriptors
    from cardea_vcs_ops import descriptors as vcs_descriptors

    declared = {d.name: d.cardea.credential for d in vcs_descriptors()}
    # Every repository-host call uses the `vcs` binding; only a review asks for its own first.
    assert declared.pop("vcs.review") == "vcs:review"
    assert set(declared.values()) == {"vcs"}
    assert declared["vcs.push_branch"] == "vcs"
    assert {d.name: d.cardea.credential for d in email_descriptors()} == {"email.send": "email"}


def test_a_group_or_pool_binding_applies_only_inside_its_own_namespace(tmp_path: Path) -> None:
    """Group names are unique per namespace, not globally: two namespaces may each have a group
    `cardea` with a pool `dev`, and a binding for one must not reach the other."""
    credentials = Credentials(
        config(
            tmp_path,
            [
                {"purpose": MODEL, "pool": "cardea.dev", "namespace": "ns-a", "secret": "team-api"},
                {"purpose": MODEL, "group": "cardea", "namespace": "ns-a", "secret": "owner-b-api"},
            ],
        )
    )
    mine = Identity("cardea.dev.0", "owner-a", "ns-a", "cardea", "cardea.dev")
    alike = Identity("cardea.dev.0", "owner-b", "ns-b", "cardea", "cardea.dev")
    chosen = credentials.choose(mine, MODEL)
    assert chosen is not None and (chosen.selector, chosen.secret) == ("pool", "team-api")
    assert credentials.choose(alike, MODEL) is None
    # The same name in the other namespace is a different binding.
    both = Credentials(
        config(
            tmp_path,
            [
                {"purpose": MODEL, "group": "cardea", "namespace": "ns-a", "secret": "team-api"},
                {"purpose": MODEL, "group": "cardea", "namespace": "ns-b", "secret": "owner-b-api"},
            ],
        )
    )
    in_a, in_b = both.choose(mine, MODEL), both.choose(alike, MODEL)
    assert in_a is not None and in_a.secret == "team-api"
    assert in_b is not None and in_b.secret == "owner-b-api"
    # Agent and supervisor identifiers are global principals, so they need no namespace.
    global_ids = Credentials(
        config(tmp_path, [{"purpose": MODEL, "supervisor": "owner-b", "secret": "team-api"}])
    )
    assert global_ids.choose(alike, MODEL) is not None
    assert global_ids.choose(mine, MODEL) is None
