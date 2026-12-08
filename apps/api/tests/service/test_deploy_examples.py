"""The small-host deployment examples (ADR-030) stay valid against the current models."""

import configparser
import importlib.util
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import threading
from pathlib import Path
from typing import Any

import pytest
from cryptography import x509

from cardea.hosts import launcher
from cardea.service.harnesses import HarnessFile
from cardea.service.models import Provisioning, ServiceConfig

KIT = Path(__file__).resolve().parents[4] / "deploy" / "small-host"


def unit(path: Path) -> configparser.ConfigParser:
    parser = configparser.ConfigParser(strict=False, interpolation=None)
    parser.optionxform = str  # type: ignore[assignment,method-assign]  # keys are case-sensitive
    parser.read_string(path.read_text())
    return parser


def service_config(name: str) -> ServiceConfig:
    config = json.loads((KIT / "cardea" / name).read_text())
    config["network"]["host"] = "10.0.0.2"  # placeholder in the example
    return ServiceConfig.model_validate(config)


def test_service_config_example_is_valid() -> None:
    parsed = service_config("config.json")
    assert parsed.network is not None and parsed.agent_session is not None


def test_provisioning_example_is_valid_and_grants_schedules() -> None:
    document = Provisioning.model_validate_json(
        (KIT / "cardea" / "provision.telos.json").read_text()
    )
    rights = {p.operation for p in document.permissions if p.principal_id == "telos"}
    assert {"tasks.schedule", "models.invoke", "mail.send"} <= rights
    assert {p.principal_id for p in document.platform} == {"platform"}


def test_readme_requires_a_private_store_directory() -> None:
    readme = (KIT / "README.md").read_text()
    assert "-m 0700 /var/lib/cardea" in readme and "unsafe_directory" in readme


def test_isolated_workers_can_import_the_kernel_from_the_kit_venv() -> None:
    # Every kit worker runs the kit venv's Python with -I, which ignores PYTHONPATH, so the
    # kernel source must be on that venv's own path (found on the first Debian host run).
    workers = json.loads((KIT / "cardea" / "cardea-host-workers.json").read_text())["workers"]
    kit_python = "/opt/cardea/apps/api/.venv/bin/python"
    isolated = [w for w in workers.values() if w["argv"][:2] == [kit_python, "-I"]]
    assert isolated, "the kit's workers no longer use the kit venv; revisit the README step"
    pyproject = (KIT.parents[1] / "apps" / "api" / "pyproject.toml").read_text()
    assert "[build-system]" not in pyproject  # so `uv sync` does not install `cardea` itself
    readme = (KIT / "README.md").read_text()
    pth = "echo /opt/cardea/apps/api/src > /opt/cardea/apps/api/.venv/lib/python3.13/site-packages/"
    assert pth in readme


# Confined workers


def test_worker_configuration_passes_the_helper_checks() -> None:
    config = json.loads((KIT / "cardea" / "cardea-host-workers.json").read_text())
    assert set(config) == {"profiles", "workers"}
    for name, entry in config["profiles"].items():
        assert re.fullmatch(launcher.NAME, name)
        launcher.validate_profile(entry)
    for name, entry in config["workers"].items():
        assert re.fullmatch(launcher.NAME, name)
        launcher.validate_worker(entry, config["profiles"])
    # Browsers start one at a time on a small host.
    assert config["profiles"]["browser"]["concurrency"] == 1
    # The sandbox binds /usr only: a worker that runs git over TLS needs the CA bundle.
    git_workers = [w for w in config["workers"].values() if "vcs.push_branch" in w["argv"]]
    assert git_workers
    for entry in git_workers:
        assert "/etc/ssl/certs" in entry["read_only"]


def test_the_kit_workers_file_passes_the_helpers_whole_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Profiles and workers together, including that no profile shares a per-agent cache."""
    path = tmp_path / "workers.json"
    path.write_text((KIT / "cardea" / "cardea-host-workers.json").read_text())
    monkeypatch.setattr(launcher, "WORKERS_CONFIG", path)
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    real = Path.lstat

    def owned_by_root(self: Path) -> os.stat_result:
        info = real(self)
        if self == path:
            return os.stat_result((info.st_mode & ~0o022, *info[1:4], 0, *info[5:]))
        return info

    monkeypatch.setattr(Path, "lstat", owned_by_root)
    config = launcher.worker_config()
    assert "workspace" in config["profiles"] and "agent-workspace" in config["workers"]


def test_confined_config_names_an_installed_session_profile() -> None:
    parsed = service_config("config.confined.json")
    workers = json.loads((KIT / "cardea" / "cardea-host-workers.json").read_text())
    session = parsed.agent_session
    assert parsed.host_execution and session is not None
    assert session.confined_profile in workers["workers"][session.confined_worker]["profiles"]
    profile = workers["profiles"][session.confined_profile]
    assert profile["network"]["policy"] == "model_api_only"
    # ADR-043: the kit's session keeps the subscription token its profile loads (deployed teams
    # run on one) and reaches the model only through the kernel's proxy, which meters the call
    # and enforces the run's budget but never reads the token. No secret or binding is needed.
    assert session.model_proxy and session.price is not None and parsed.credentials is None
    assert profile["model"] == "proxy" and "credential" in profile
    assert profile["network"]["hosts"] == []


def test_harness_registry_example_runs_every_harness_confined() -> None:
    """ADR-033: each harness runs under a worker that lists its profile; the profile reaches
    only its provider's host, holds the credential, and the worker runs the entry's kind."""
    parsed = service_config("config.harnesses.json")
    assert parsed.host_execution and parsed.agent_session is None
    assert parsed.harnesses_file == Path("/etc/cardea-host-harnesses.json")
    registry = HarnessFile.model_validate_json(
        (KIT / "cardea" / "cardea-host-harnesses.json").read_text()
    )
    workers = json.loads((KIT / "cardea" / "cardea-host-workers.json").read_text())
    assert {h.kind for h in registry.harnesses} == {"claude-agent-sdk", "opencode"}
    for entry in registry.harnesses:
        assert entry.confined is not None and entry.credential is None, entry.id
        worker = workers["workers"][entry.confined.worker]
        assert entry.confined.profile in worker["profiles"]
        assert worker["argv"][-2:] == ["-m", "cardea.hosts.session_worker"]
        assert worker.get("env", {}).get("CARDEA_HARNESS_KIND", "claude-agent-sdk") == entry.kind
        profile = workers["profiles"][entry.confined.profile]
        assert profile["network"]["policy"] == "model_api_only"
        if entry.model_proxy:
            # ADR-043: the unit has no route to the provider; its subscription token stays
            # with the session, which the proxy only meters (pass-through).
            assert profile["model"] == "proxy" and profile["network"]["hosts"] == []
            assert "credential" in profile and parsed.credentials is None
        else:
            assert "credential" in profile
        assert profile["jit"] is True  # Node (Claude Code) and Bun (OpenCode) need a JIT
        if entry.provider is not None:
            assert entry.provider.base_url.host in profile["network"]["hosts"]
            binary = worker["env"]["CARDEA_OPENCODE_BINARY"]
            assert entry.package.binary == Path(binary)
            assert any(binary.startswith(path + "/") for path in worker["read_only"])


def test_the_kit_also_has_a_keyless_profile_for_principals_bound_to_an_api_key() -> None:
    """ADR-043: only an API key keeps the key out of the session. The kit's `claude-proxy`
    profile loads no credential and its egress proxy allows no host; the `agent` worker runs
    under it and under the subscription profile."""
    workers = json.loads((KIT / "cardea" / "cardea-host-workers.json").read_text())
    profile = workers["profiles"]["claude-proxy"]
    launcher.validate_profile(profile)
    assert profile["model"] == "proxy" and "credential" not in profile
    assert profile["network"]["hosts"] == []
    assert set(workers["workers"]["agent"]["profiles"]) == {"session", "claude-proxy"}
    # Neither profile needs a secret in the kernel's configuration to start: an API key is added
    # by a `model:anthropic` binding when a host chooses `claude-proxy`.
    # The team kit runs its sessions under the default `session` profile: its deployed teams'
    # subscription token keeps working, through the proxy.
    team = KIT.parent / "team-kit"
    for name in ("team.host.example.json", "team.host.board.example.json"):
        host = json.loads((team / name).read_text())
        assert host.get("session_profile", "session") == "session"
    assert workers["profiles"]["session"]["model"] == "proxy"


def test_proxy_enforces_the_same_hosts_as_each_profile() -> None:
    squid = (KIT / "cardea" / "squid-workers.conf").read_text()
    profiles = json.loads((KIT / "cardea" / "cardea-host-workers.json").read_text())["profiles"]
    for name, entry in profiles.items():
        network = entry["network"]
        if network["policy"] in {"none", "loopback"}:
            # No proxy port: the job has no route out, so squid must not serve it either.
            assert "proxy" not in network and f"name={name}" not in squid
            assert f"{name}_hosts" not in squid
            continue
        assert f"http_port {network['proxy']} name={name}" in squid
        listed = re.search(rf"^acl {name}_hosts dstdomain -n (.+)$", squid, re.MULTILINE)
        if network["policy"] == "public_web":
            # No host list: the port allows any destination that non_public does not refuse.
            assert listed is None and f"\nhttp_access allow {name}_port\n" in squid
            continue
        if not network["hosts"]:
            # A `model: proxy` profile (ADR-043): its port exists, and allows nothing.
            assert entry["model"] == "proxy" and listed is None
            rules = [x for x in squid.splitlines() if x.strip() and not x.startswith("#")]
            assert not [x for x in rules if f"{name}_hosts" in x]
            continue
        assert listed is not None and listed.group(1).split() == network["hosts"]


def test_the_proxy_file_carries_every_profiles_egress_rules() -> None:
    """Each profile's `hosts` and `registries` reach the proxy as the helper renders them,
    and after the deny rules, so the host's own and private addresses stay refused."""
    lines = [
        line.strip()
        for line in (KIT / "cardea" / "squid-workers.conf").read_text().splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    last_deny = max(i for i, line in enumerate(lines) if line.startswith("http_access deny non"))
    profiles = json.loads((KIT / "cardea" / "cardea-host-workers.json").read_text())["profiles"]
    for name, entry in profiles.items():
        for rule in launcher.egress_rules(name, entry["network"]):
            assert rule in lines, (name, rule)
            if rule.startswith("http_access"):
                assert lines.index(rule) > last_deny, rule
    # Registries are allowed only by CONNECT to port 443, never for plain HTTP.
    registries = [line for line in lines if "_registries" in line and "http_access" in line]
    assert registries and all(line.endswith("CONNECT tls_port") for line in registries)


def test_every_domain_list_matches_only_the_name_the_client_sent() -> None:
    """Without `-n` squid looks up the name of an IP address in a request and may match that
    against the list: a `CONNECT <ip>:443` would pass for a host the profile does not name."""
    for name in ("squid-workers.conf", "strict-cache/squid-coding.conf"):
        lines = [
            line
            for line in (KIT / "cardea" / name).read_text().splitlines()
            if line.startswith("acl ") and " dstdomain " in line
        ]
        assert lines, name
        assert all(re.match(r"acl \S+ dstdomain -n [a-z]", line) for line in lines), lines
    profiles = json.loads((KIT / "cardea" / "cardea-host-workers.json").read_text())["profiles"]
    for name, entry in profiles.items():
        rules = launcher.egress_rules(name, entry["network"])
        assert all("dstdomain -n " in line for line in rules if " dstdomain " in line), rules


def test_proxy_config_is_standalone_and_denies_by_default() -> None:
    """The kit replaces Debian's squid.conf, whose localhost allow and wildcard port would
    otherwise relay every destination for loopback clients."""
    lines = [
        line.strip()
        for line in (KIT / "cardea" / "squid-workers.conf").read_text().splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    assert not [line for line in lines if line.split()[0] == "include"]
    assert not [line for line in lines if "localhost" in line and "allow" in line]
    ports = [line for line in lines if line.startswith("http_port")]
    assert ports
    for line in ports:
        match = re.fullmatch(r"http_port (127\.\d+\.\d+\.\d+):(\d+) name=([a-z][a-z0-9-]*)", line)
        assert match is not None, line  # explicit loopback address, never a wildcard
        assert match.group(1) != "127.0.0.1", line  # the tool endpoints' address
    for line in lines:
        assert not line.startswith(("https_port", "icp_port 3130", "snmp_port")), line
    profiles = json.loads((KIT / "cardea" / "cardea-host-workers.json").read_text())["profiles"]
    public = {n for n, p in profiles.items() if p["network"]["policy"] == "public_web"}
    access = [line for line in lines if line.startswith("http_access")]
    allows = [line for line in access if line.startswith("http_access allow")]
    for line in allows:
        paired = re.fullmatch(r"http_access allow ([a-z][a-z0-9-]*)_port \1_hosts", line)
        # A profile's package registries: TLS only (ADR-037 question 8).
        registries = re.fullmatch(
            r"http_access allow ([a-z][a-z0-9-]*)_port \1_registries CONNECT tls_port", line
        )
        unrestricted = re.fullmatch(r"http_access allow ([a-z][a-z0-9-]*)_port", line)
        # Only a public_web profile's port may allow without a host list.
        assert paired or registries or (unrestricted and unrestricted.group(1) in public), line
    first_allow = access.index(allows[0])
    for rule in (
        "deny to_localhost",
        "deny to_linklocal",
        "deny non_public",
        "deny CONNECT !tls_port",
        "deny !safe_ports",
    ):
        assert access.index(f"http_access {rule}") < first_allow
    assert access[-1] == "http_access deny all"
    refused = " ".join(
        line.split(" ", 3)[3] for line in lines if line.startswith("acl non_public dst")
    )
    for network in (
        "10.0.0.0/8",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "127.0.0.0/8",
        "169.254.0.0/16",
        "100.64.0.0/10",
        "224.0.0.0/4",
        "fc00::/7",
        "fe80::/10",
        "::1/128",
    ):
        assert network in refused.split(), network


def worker_env_links_copy(workers: dict[str, Any]) -> bool:
    """The cache and the venv sit on different filesystems (host disk and the unit's tmpfs):
    uv would warn on every install about hard links."""
    return bool(workers["workers"]["agent-workspace"]["env"]["UV_LINK_MODE"] == "copy")


def test_workspace_profile_is_a_session_sized_for_the_repositorys_own_checks() -> None:
    """ADR-042: PyPI through a relay, a private loopback, the try profile's toolchain and a
    persistent cache; ADR-043: the model through the kernel's endpoint, with the session
    profile's subscription token and no model host of its own."""
    workers = json.loads((KIT / "cardea" / "cardea-host-workers.json").read_text())
    profile = workers["profiles"]["workspace"]
    assert {k: profile[k] for k in launcher.LIMITS} == {
        "memory_mb": 3072,
        "cpu_percent": 200,
        "tasks": 512,
        "wall_seconds": 3600,
        "scratch_mb": 2048,
        "output_kb": 64,
    }
    network = profile["network"]
    assert network["policy"] == "workspace" and network["hosts"] == []
    assert network["registries"] == ["pypi.org", "files.pythonhosted.org"]
    assert profile["cache"] == "workspace" and profile["jit"] is True
    # Its cache is each agent's own, and never `try`'s: env.try is the gate (ADR-042).
    assert profile["cache_per_agent"] is True
    assert workers["profiles"]["try"]["cache"] != profile["cache"]
    assert not workers["profiles"]["try"].get("cache_per_agent")
    assert profile["cache"] not in {
        p["cache"] for n, p in workers["profiles"].items() if n != "workspace" and "cache" in p
    }
    assert worker_env_links_copy(workers)
    # The same subscription token and pass-through as `session` (ADR-043): the profile keeps
    # its credential, and neither has a route to the model provider.
    session = workers["profiles"]["session"]
    assert profile["credential"] == session["credential"]
    assert profile["model"] == session["model"] == "proxy"
    assert network["hosts"] == session["network"]["hosts"] == []
    worker = workers["workers"]["agent-workspace"]
    assert worker["profiles"] == ["workspace"] and worker["argv"][-2:] == [
        "-m",
        "cardea.hosts.session_worker",
    ]
    # The `try` profile's toolchain image and the CA bundle (the sandbox binds /usr only).
    assert "/opt/cardea-try/toolchain" in worker["read_only"]
    assert "/etc/ssl/certs" in worker["read_only"]
    assert worker["env"]["SSL_CERT_FILE"] == "/etc/ssl/certs/ca-certificates.crt"
    # A small host's `session` profile and worker stay as they were.
    assert "/opt/cardea-try/toolchain" not in workers["workers"]["agent"]["read_only"]
    assert workers["workers"]["agent"]["profiles"] == ["session", "claude-proxy"]
    # The registries are the try profile's package indexes.
    assert set(network["registries"]) <= set(workers["profiles"]["try"]["network"]["hosts"])


def test_the_workspace_relay_connects_the_profiles_socket_to_its_squid_port() -> None:
    workers = json.loads((KIT / "cardea" / "cardea-host-workers.json").read_text())
    network = workers["profiles"]["workspace"]["network"]
    socket_unit = unit(KIT / "cardea" / "cardea-proxy-workspace.socket")
    service = unit(KIT / "cardea" / "cardea-proxy-workspace.service")
    # The path the profile names is the one the socket unit listens on, for the worker group.
    assert socket_unit["Socket"]["ListenStream"] == network["relay"]
    assert re.fullmatch(launcher.RELAY, network["relay"])
    assert socket_unit["Socket"]["SocketGroup"] == "cardea-worker"
    assert (
        socket_unit["Socket"]["SocketMode"] == "0660"
        and socket_unit["Socket"]["SocketUser"] == "root"
    )
    assert socket_unit["Install"]["WantedBy"] == "sockets.target"
    # Activated by connections only, and relaying to nothing but the profile's squid port.
    exec_start = service["Service"]["ExecStart"].split()
    assert exec_start[0] == "/usr/lib/systemd/systemd-socket-proxyd"
    assert exec_start[-1] == network["proxy"]
    assert service["Unit"]["Requires"] == "cardea-proxy-workspace.socket"
    assert service["Service"]["IPAddressDeny"] == "any"
    assert service["Service"]["IPAddressAllow"] == network["proxy"].split(":")[0] + "/32"
    assert service["Service"]["RestrictAddressFamilies"] == "AF_UNIX AF_INET"
    assert (
        service["Service"]["CapabilityBoundingSet"] == ""
        and "[Install]" not in (KIT / "cardea" / "cardea-proxy-workspace.service").read_text()
    )


def test_the_kernel_makes_the_attempts_endpoint_sockets_where_it_may_already_write() -> None:
    """The directory is inside the spool, which the kernel unit may write but not as root's:
    the helper makes it the kernel's own (`0700`), so no drop-in is needed."""
    drop_in = unit(KIT / "cardea" / "cardea-kernel.service.d" / "host-execution.conf")["Service"]
    assert drop_in["ReadWritePaths"] == str(launcher.ROOT)
    assert launcher.ENDPOINT_SOCKETS.parent == launcher.ROOT
    assert not (KIT / "cardea" / "cardea-kernel.service.d" / "workspace-endpoint.conf").exists()
    # The unit binds the socket from the job's own staging directory, never from this one.
    assert launcher.bound_socket("a" * 32) == launcher.ROOT / ("a" * 32) / launcher.ENDPOINT_NAME


def test_the_caches_have_a_mount_unit_for_a_filesystem_of_their_own() -> None:
    """ADR-042: an agent can fill its cache, and a full disk under the kernel's store crash-loops
    the kernel. The helper's refusals (`cache_unavailable`, `cache_full`) rest on this mount."""
    path = KIT / "cardea" / "var-lib-cardea\\x2dhost-cache.mount"
    mount = unit(path)
    # A mount unit is named for its mount point; systemd refuses one that is not.
    assert mount["Mount"]["Where"] == str(launcher.CACHE_ROOT) == "/var/lib/cardea-host/cache"
    escaped = str(launcher.CACHE_ROOT).strip("/").replace("-", "\\x2d").replace("/", "-")
    assert path.name == f"{escaped}.mount"
    assert mount["Mount"]["Type"] == "ext4" and "loop" in mount["Mount"]["Options"].split(",")
    assert {"nosuid", "nodev"} <= set(mount["Mount"]["Options"].split(","))
    assert mount["Unit"]["Before"] == "cardea-kernel.service"
    assert mount["Install"]["WantedBy"] == "local-fs.target"
    # The image is outside the kernel's store and the workers' spool.
    image = Path(mount["Mount"]["What"])
    assert launcher.ROOT not in image.parents and Path("/var/lib/cardea") not in image.parents
    # The kit's own setup makes that image, and names the same unit.
    setup = importlib.util.spec_from_file_location(
        "teamsetup", KIT.parent / "team-kit" / "teamsetup.py"
    )
    assert setup is not None and setup.loader is not None
    module = importlib.util.module_from_spec(setup)
    setup.loader.exec_module(module)
    assert path.name == module.CACHE_MOUNT and str(image) == module.CACHE_IMAGE


def test_the_kit_session_config_accepts_the_workspace_profile() -> None:
    workers = json.loads((KIT / "cardea" / "cardea-host-workers.json").read_text())
    config = json.loads((KIT / "cardea" / "config.confined.json").read_text())
    config["network"]["host"] = "10.0.0.2"
    config["agent_session"] |= {
        "workspace_profile": "workspace",
        "workspace_worker": "agent-workspace",
    }
    session = ServiceConfig.model_validate(config).agent_session
    assert session is not None and session.workspace_profile is not None
    assert session.workspace_profile in workers["workers"][session.workspace_worker]["profiles"]
    # It is opt-in: a small host's example keeps its one `session` profile for every run.
    assert (
        "workspace_profile"
        not in json.loads((KIT / "cardea" / "config.confined.json").read_text())["agent_session"]
    )


def test_kernel_drop_in_allows_the_sudo_helper() -> None:
    service = unit(KIT / "cardea" / "cardea-kernel.service")["Service"]
    drop_in = unit(KIT / "cardea" / "cardea-kernel.service.d" / "host-execution.conf")["Service"]
    assert service["NoNewPrivileges"] == "yes" and drop_in["NoNewPrivileges"] == "no"
    assert drop_in["ReadWritePaths"] == str(launcher.ROOT)


# SPIRE


def test_spire_units_match_the_configuration() -> None:
    server = unit(KIT / "spire" / "spire-server.service")["Service"]
    agent = unit(KIT / "spire" / "spire-agent.service")["Service"]
    assert server["ExecStart"].endswith("-config /etc/spire/server.conf")
    assert server["User"] == "spire" and server["StateDirectory"] == "spire/server"
    server_conf = (KIT / "spire" / "server.conf").read_text()
    assert 'data_dir = "/var/lib/spire/server"' in server_conf
    assert f'socket_path = "/run/{server["RuntimeDirectory"]}/api.sock"' in server_conf
    # Join-token bootstrap: an optional environment file, emptied after first attestation.
    assert agent["EnvironmentFile"] == "-/etc/spire/agent-join-token.env"
    assert agent["ExecStart"].endswith("-config /etc/spire/agent.conf $SPIRE_AGENT_JOIN")
    agent_conf = (KIT / "spire" / "agent-cardea.conf").read_text()
    assert 'data_dir = "/var/lib/spire/agent"' in agent_conf
    socket_path = f"/run/{agent['RuntimeDirectory']}/agent.sock"
    assert f'socket_path = "{socket_path}"' in agent_conf
    assert service_config("config.json").spiffe_socket == f"unix://{socket_path}"
    kernel = unit(KIT / "cardea" / "cardea-kernel.service")["Unit"]
    assert kernel["Requires"] == "spire-agent.service"


# TLS


def openssl3() -> str:
    path = shutil.which("openssl")
    if path is None:
        pytest.skip("openssl is not installed")
    version = subprocess.run([path, "version"], capture_output=True, text=True).stdout
    if not version.startswith("OpenSSL 3"):
        pytest.skip(f"make-tls.sh needs OpenSSL 3, found {version.strip()}")
    return path


@pytest.mark.loopback
def test_make_tls_certificates_pass_strict_verification(tmp_path: Path) -> None:
    openssl3()
    out = tmp_path / "tls"
    subprocess.run(
        ["sh", str(KIT / "cardea" / "make-tls.sh"), "127.0.0.1", str(out)],
        check=True,
        capture_output=True,
    )
    assert sorted(p.name for p in out.iterdir()) == ["ca.crt", "ca.key", "server.crt", "server.key"]
    ca = x509.load_pem_x509_certificate((out / "ca.crt").read_bytes())
    leaf = x509.load_pem_x509_certificate((out / "server.crt").read_bytes())
    ca_usage = ca.extensions.get_extension_for_class(x509.KeyUsage)
    assert ca_usage.critical and ca_usage.value.key_cert_sign and ca_usage.value.crl_sign
    assert ca.extensions.get_extension_for_class(x509.BasicConstraints).value.ca
    leaf_usage = leaf.extensions.get_extension_for_class(x509.KeyUsage)
    assert leaf_usage.critical and leaf_usage.value.digital_signature
    leaf.extensions.get_extension_for_class(x509.AuthorityKeyIdentifier)
    leaf.extensions.get_extension_for_class(x509.SubjectKeyIdentifier)

    # A real handshake with the default client context, which is strict on Python 3.13.
    server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_context.load_cert_chain(out / "server.crt", out / "server.key")
    client_context = ssl.create_default_context(cafile=out / "ca.crt")
    client_context.verify_flags |= ssl.VERIFY_X509_STRICT
    with socket.create_server(("127.0.0.1", 0)) as listener:
        port = listener.getsockname()[1]

        def serve() -> None:
            connection, _ = listener.accept()
            with server_context.wrap_socket(connection, server_side=True) as tls:
                tls.recv(1)

        thread = threading.Thread(target=serve)
        thread.start()
        with (
            socket.create_connection(("127.0.0.1", port)) as raw,
            client_context.wrap_socket(raw, server_hostname="127.0.0.1") as tls,
        ):
            assert tls.version() == "TLSv1.3"
            tls.sendall(b"x")
        thread.join(timeout=5)


def test_coding_profile_fits_code_session() -> None:
    """The `coding` profile and its worker carry code.session (ADR-037): the descriptor's
    timeout and artifact size, the model API only, and read-only host-owner inputs."""
    from cardea_coding_ops import claude_code, descriptors
    from cardea_coding_ops.session import fixed_env

    from cardea.service.operations import OperationDescriptor
    from cardea.service.repositories import Registry

    workers = json.loads((KIT / "cardea" / "cardea-host-workers.json").read_text())
    profile = workers["profiles"]["coding"]
    worker = workers["workers"]["code-session"]
    (path,) = [p for p in descriptors() if p.name == "code.session.json"]
    descriptor = OperationDescriptor.model_validate_json(path.read_text())
    executor = descriptor.cardea.executor
    assert executor is not None
    assert (executor.profile, executor.worker) == ("coding", "code-session")
    assert worker["profiles"] == ["coding"]
    assert descriptor.cardea.timeout_seconds <= profile["wall_seconds"]
    # The bundle is base64 in the output document, plus room for the summary.
    bundle = 4 * descriptor.cardea.max_artifact_bytes // 3
    assert bundle + 262144 <= profile["output_kb"] * 1024 <= launcher.MAX_OUTPUT
    assert profile["network"]["policy"] == "model_api_only"
    assert profile["network"]["hosts"] == ["api.anthropic.com"] and "credential" in profile
    # ADR-037 question 8: PyPI by default; other registries are the host owner's opt-in.
    assert profile["network"]["registries"] == ["pypi.org", "files.pythonhosted.org"]
    coding = json.loads((KIT / "cardea" / "cardea-coding.json").read_text())
    assert worker["env"]["CARDEA_CODING_CONFIG"] == "/opt/cardea-code/coding.json"
    # Repositories live in the host's one registry, which the kernel reads too (ADR-037).
    assert "repositories" not in coding
    registry = "/opt/cardea-code/repositories.json"
    assert worker["env"]["CARDEA_REPOSITORIES"] == registry
    drop_in = unit(KIT / "cardea" / "cardea-kernel.service.d" / "repositories.conf")
    assert drop_in["Service"]["Environment"] == f"CARDEA_REPOSITORIES={registry}"
    entries = Registry.model_validate_json((KIT / "cardea" / "repositories.json").read_text())
    for repository in entries.repositories.values():
        assert repository.source.startswith("/opt/cardea-code/")
    assert any(path == "/opt/cardea-code" for path in worker["read_only"])
    fixed_env(coding["gate_env"])
    assert coding["dependencies"] == "registries"
    cache = json.loads((KIT / "cardea" / "strict-cache" / "coding.json").read_text())
    assert cache["harness"] == coding["harness"]
    harness = coding["harness"]
    assert harness["kind"] == "claude-code" and harness["credential_kind"] == "oauth_token"
    assert "--bare" not in claude_code.argv({**harness, "binary": "/opt/x/claude"})
    gates = sum(g.timeout_seconds or 0 for r in entries.repositories.values() for g in r.gates)
    assert harness["timeout_seconds"] + gates <= descriptor.cardea.timeout_seconds


def test_vcs_profile_and_workers_fit_the_vcs_operations() -> None:
    """The `vcs` profile (ADR-037): the repository host only, the gate callback, a staged
    change bundle, and one worker per operation that runs its handler, then reconciler."""
    import cardea_vcs_ops
    from cardea_vcs_ops.config import PersonalAccessTokensConfig, VcsConfig

    workers = json.loads((KIT / "cardea" / "cardea-host-workers.json").read_text())
    profile = workers["profiles"]["vcs"]
    assert profile["network"]["policy"] == "allow_list" and profile["kernel_callback"] is True
    assert profile["network"]["hosts"] == ["api.github.com", "github.com"]
    assert profile["input_kb"] * 1024 >= 10 * 1048576 and "credential" not in profile
    # Two identities (ADR-037 amendment 2026-11-17): the author bot and the reviewer.
    assert sorted(profile["credentials"]) == ["github-author", "github-reviewer"]
    launcher.validate_profile(profile)
    for descriptor in cardea_vcs_ops.descriptors():
        executor = descriptor.cardea.executor
        assert executor is not None and executor.profile == "vcs"
        worker = workers["workers"][executor.worker]
        assert worker["profiles"] == ["vcs"]
        entries = worker["argv"][worker["argv"].index("cardea.hosts.operation_worker") + 1 :]
        assert entries[0] == descriptor.name
        reconciler = descriptor.cardea.reconciler
        assert entries[1:] == ([reconciler] if reconciler else [])
        assert descriptor.cardea.timeout_seconds <= profile["wall_seconds"]
        assert worker["env"]["CARDEA_VCS_CONFIG"].startswith("/opt/cardea-vcs/")
        # The same repository registry as the kernel and code.session, bound read-only.
        registry = worker["env"]["CARDEA_REPOSITORIES"]
        assert registry == workers["workers"]["code-session"]["env"]["CARDEA_REPOSITORIES"]
        assert registry in worker["read_only"]
    # The worker's configuration holds no secret: the token is the profile's credential.
    config = VcsConfig.model_validate_json((KIT / "cardea" / "cardea-vcs.json").read_text())
    assert isinstance(config.credentials, PersonalAccessTokensConfig)
    assert set(config.credentials.tokens) == set(profile["credentials"])
    assert config.credentials.default == "github-author"
    # The generic defaults: no APPROVE, nobody on the reviewer token, no merging; the
    # README says how a host owner enables them for a reviewer pool.
    assert config.allow_approve is False and config.credentials.pools == {}
    assert config.merge is None


def test_the_strict_cache_option_is_a_matching_set(monkeypatch: pytest.MonkeyPatch) -> None:
    """ADR-037 question 8: `dependencies: cache` is strict only with a profile and proxy that
    allow no registry, so the kit ships all three together, and a mismatch is refused."""
    from cardea_coding_ops.session import dependency_env, fixed_env

    from cardea.service.operations import OperationRejected

    strict = KIT / "cardea" / "strict-cache"
    coding = json.loads((strict / "coding.json").read_text())
    network = json.loads((strict / "coding-network.json").read_text())
    workers = json.loads((KIT / "cardea" / "cardea-host-workers.json").read_text())
    default = workers["profiles"]["coding"]
    # The same profile, minus the registries.
    assert network == {k: v for k, v in default["network"].items() if k != "registries"}
    launcher.validate_profile({**default, "network": network})
    # The squid lines are exactly what the helper renders for that network.
    lines = [
        line.strip()
        for line in (strict / "squid-coding.conf").read_text().splitlines()
        if line.strip() and not line.startswith("#")
    ]
    assert lines == launcher.egress_rules("coding", network)
    assert not [line for line in lines if "registries" in line]
    # The cache configuration: no network for the gates, the read-only cache instead.
    assert coding["dependencies"] == "cache"
    offline = fixed_env(coding["gate_env"])
    assert offline["UV_OFFLINE"] == "1" and offline["PIP_NO_INDEX"] == "1"
    assert all(v.startswith("/opt/cardea-code/cache") for k, v in offline.items() if "/" in v)

    def told(registries: list[str]) -> dict[str, str]:
        return {"CARDEA_REGISTRIES": ",".join(registries)}

    # Matching pairs pass; each half with the other variant is refused, as the worker sees
    # what the helper sets for the profile.
    default_coding = json.loads((KIT / "cardea" / "cardea-coding.json").read_text())
    proxy = {"HTTPS_PROXY": "http://127.0.10.5:3128"}
    cases = [
        (coding, told([]), None),
        (default_coding, told(default["network"]["registries"]) | proxy, None),
        (coding, told(default["network"]["registries"]), "dependencies_mismatch"),
        (default_coding, told([]) | proxy, "dependencies_mismatch"),
    ]
    for config, env, refused in cases:
        for name in ("CARDEA_REGISTRIES", "HTTPS_PROXY"):
            monkeypatch.delenv(name, raising=False)
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        if refused is None:
            dependency_env(config)
        else:
            with pytest.raises(OperationRejected) as error:
                dependency_env(config)
            assert error.value.code == refused


def test_the_kit_json_files_have_no_duplicate_keys() -> None:
    """A duplicated worker name would silently keep only the last definition."""

    def unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
        keys = [k for k, _ in pairs]
        assert len(keys) == len(set(keys)), sorted(k for k in keys if keys.count(k) > 1)
        return dict(pairs)

    for path in sorted((KIT / "cardea").glob("*.json")):
        json.loads(path.read_text(), object_pairs_hook=unique)


def test_the_try_profile_reaches_the_repository_host_without_a_credential() -> None:
    # env.try fetches a commit the mirror lacks from the host (registry git_url), through
    # the proxy and unauthenticated; the sandbox never holds a credential.
    workers = json.loads((KIT / "cardea" / "cardea-host-workers.json").read_text())
    profile = workers["profiles"]["try"]
    assert profile["network"]["hosts"] == ["pypi.org", "files.pythonhosted.org", "github.com"]
    assert "credentials" not in profile and "credential" not in profile
    squid = (KIT / "cardea" / "squid-workers.conf").read_text()
    assert "acl try_hosts dstdomain -n pypi.org files.pythonhosted.org github.com\n" in squid
