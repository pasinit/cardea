"""Debian-only enforcement probes for confined worker profiles (ADR-028).

Skipped unless ``CARDEA_CONFINED_DEBIAN=1`` on Linux. Run them in the disposable M2 Debian
13 guest as the unprivileged kernel account, with the M2 helper installed from this source
tree and these test-only profiles installed by root:

    python3 -I apps/api/tests/hosts/test_confined_debian.py > /etc/cardea-host-workers.json
    chmod 0644 /etc/cardea-host-workers.json   # root-owned, not group/world writable

The ``probe-allow`` profile needs an HTTP CONNECT proxy on 127.0.10.1:3128 that allows only
``example.org`` (for example Squid with ``acl allowed dstdomain example.org``). The probe
worker runs fixed probes chosen by name; it never executes caller-supplied code. Install it
only on a disposable test host.

The ``workspace`` tests (ADR-042) additionally need the kit's own workspace setup, which
``experiments/workspace-boundary-fit/host-setup.sh`` installs on a disposable host: the kit's
``squid-workers.conf`` (the ``workspace`` port), the ``cardea-proxy-workspace`` relay units, the
caches' own filesystem (a sparse image and its mount unit), ``socat``, ``make`` and ``uv``, with
the source tree at ``/opt/cardea``. The cache-filesystem tests also need passwordless ``sudo``.
Set ``CARDEA_WORKSPACE_DEBIAN=1``; the shot test also needs Chromium. The probe profile is the
kit's ``workspace`` profile less its credential, and the probe worker has the kit's
``agent-workspace`` worker's binds and environment.
"""

import asyncio
import json
import os
import platform
import shutil
import socket
import stat
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Any

import pytest

from cardea.hosts import launcher
from cardea.service.confined import WorkerFailed, Workers
from cardea.service.operations import OperationRejected
from cardea.service.tool_endpoint import ToolEndpoint

PROBE = r"""
import json, os, socket, sys
name = json.load(sys.stdin)["arguments"]["probe"]
result = {}
if name == "memory":
    blocks = []
    for _ in range(64):
        blocks.append(bytearray(8 * 1024 * 1024))
        blocks[-1][::4096] = b"x" * len(blocks[-1][::4096])
    result["allocated_mb"] = 8 * len(blocks)
elif name == "network":
    for target in (("1.1.1.1", 443), ("127.0.0.1", 22)):
        try:
            socket.create_connection(target, timeout=3).close()
            result[target[0]] = "connected"
        except OSError as error:
            result[target[0]] = type(error).__name__
    try:
        socket.getaddrinfo("example.org", 443)
        result["dns"] = "resolved"
    except OSError as error:
        result["dns"] = type(error).__name__
elif name == "proxy":
    proxy = os.environ["HTTPS_PROXY"].removeprefix("http://")
    host, port = proxy.rsplit(":", 1)
    for target in ("example.org:443", "example.com:443"):
        try:
            with socket.create_connection((host, int(port)), timeout=5) as s:
                s.sendall(f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n".encode())
                result[target] = s.recv(64).split(b"\r\n")[0].decode()
        except OSError as error:
            result[target] = type(error).__name__
elif name == "store":
    for path in ("/var/lib/cardea", "/var/lib/cardea-host", "/etc/cardea-host.json",
                 "/etc/cardea-host-workers.json", "/etc/cardea", "/home", "/root",
                 "/run/cardea/credential"):
        result[path] = os.path.exists(path)
print(json.dumps({"output": result}))
"""


# What a workspace session does inside its unit (ADR-042), as fixed probes chosen by name.
WORKSPACE_PROBE = r"""
import http.client, json, os, socket, sys, threading, urllib.request
argument = json.load(sys.stdin)["arguments"]
name = argument["probe"]
result = {}


def reach(address, timeout=3):
    try:
        socket.create_connection(address, timeout=timeout).close()
        return "connected"
    except OSError as error:
        return type(error).__name__


def connect(target):
    host, port = os.environ["HTTPS_PROXY"].removeprefix("http://").rsplit(":", 1)
    try:
        with socket.create_connection((host, int(port)), timeout=15) as s:
            s.sendall(f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n".encode())
            return s.recv(64).split(b"\r\n")[0].decode()
    except OSError as error:
        return type(error).__name__


if name == "loopback":
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen()
    port = server.getsockname()[1]
    threading.Thread(target=lambda: server.accept()[0].sendall(b"hello"), daemon=True).start()
    with socket.create_connection(("127.0.0.1", port), timeout=3) as peer:
        result["own"] = peer.recv(5).decode()
    lines = open("/proc/net/dev").read().splitlines()[2:]
    result["interfaces"] = sorted(line.split(":")[0].strip() for line in lines)
    result["host_listener"] = reach(("127.0.0.1", argument["host_port"]))
    result["other_profile_squid"] = reach(("127.0.10.1", 3128))
    result["squid_direct"] = reach(("127.0.10.8", 3128))
    result["internet"] = reach(("1.1.1.1", 443))
elif name == "endpoint":
    def post(token):
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if token:
            headers["Authorization"] = "Bearer " + token
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        conn = http.client.HTTPConnection(argument["host"], argument["port"], timeout=10)
        conn.request("POST", "/mcp", body, headers)
        return conn.getresponse().status
    result["without_token"] = post(None)
    result["with_token"] = post(argument["token"])
    result["wrong_port"] = reach((argument["host"], argument["port"] + 1))
    # `cardea-change`'s own upload: no proxy, the run's token, a body.
    upload = urllib.request.Request(
        f"http://{argument['host']}:{argument['port']}/objects",
        data=b"bundle",
        method="POST",
        headers={"Authorization": "Bearer " + argument["token"]},
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    result["upload"] = opener.open(upload, timeout=10).status
elif name == "proxy":
    for target in ("pypi.org:443", "files.pythonhosted.org:443", "api.anthropic.com:443",
                   "example.com:443"):
        result[target] = connect(target)
    # An address is refused even when it belongs to an allowed name (no reverse lookup).
    for target in argument["addresses"]:
        result[target] = connect(target)
    result["registries"] = os.environ.get("CARDEA_REGISTRIES")
print(json.dumps({"output": result}))
"""
# What a workspace session runs for the repository's own checks and the preview. Each probe is
# one argument of a worker command line, which the helper bounds at 4096 characters.
WORKSPACE_TOOLS = r"""
import json, os, subprocess, sys
argument = json.load(sys.stdin)["arguments"]
name = argument["probe"]
result = {}


def write(root, files):
    os.makedirs(root)
    for path, text in files.items():
        with open(os.path.join(root, path), "w") as stream:
            stream.write(text)


if name == "cache":
    result["before"] = sorted(os.listdir("/cache"))
    if argument["plant"]:
        with open("/cache/planted", "w") as stream:
            stream.write(argument["plant"])
elif name == "fixture":
    root = "/tmp/fixture"
    write(root, argument["files"])
    env = {**os.environ, "PATH": "/usr/local/bin:/usr/bin", "HOME": "/tmp"}
    done = subprocess.run(["make", "test"], cwd=root, env=env, capture_output=True, text=True,
                          timeout=240)
    result["returncode"] = done.returncode
    result["output"] = done.stdout[-1500:] + done.stderr[-1500:]
    cache = os.environ["UV_CACHE_DIR"]
    result["cache"] = sum(len(files) for _, _, files in os.walk(cache))
elif name == "preview":
    tool = ["/usr/bin/python3", "-I", argument["tool"]]
    root = "/tmp/site"
    write(root, argument["files"])
    env = {**os.environ, "PATH": "/usr/bin", "HOME": "/tmp"}
    served = subprocess.run([*tool, "serve"], cwd=root, env=env, capture_output=True, text=True,
                            timeout=60)
    result["serve"] = [served.returncode, served.stdout[-400:] + served.stderr[-400:]]
    if argument["shoot"]:
        shot = subprocess.run([*tool, "shot", "/", "--width", "390", "--out", "/tmp/page.png"],
                              cwd=root, env=env, capture_output=True, text=True, timeout=120)
        result["shot"] = [shot.returncode, shot.stdout[-400:] + shot.stderr[-400:]]
        try:
            png = open("/tmp/page.png", "rb").read()
            result["png"] = [png[:8].hex(), len(png)]
        except OSError as error:
            result["png"] = type(error).__name__
    subprocess.run([*tool, "stop"], cwd=root, env=env, capture_output=True, timeout=30)
print(json.dumps({"output": result}))
"""
KIT = Path(__file__).resolve().parents[4] / "deploy" / "small-host" / "cardea"
# Where the host-setup script installs the source tree: the preview tool runs from it.
SOURCE = Path("/opt/cardea")
PREVIEW_TOOL = SOURCE / "apps/api/src/cardea/runtime/preview_tool.py"


def workspace_profile() -> dict[str, Any]:
    """The kit's own `workspace` profile less its credential, and two probe workers with the
    kit's `agent-workspace` binds and environment."""
    kit = json.loads((KIT / "cardea-host-workers.json").read_text())
    profile = {k: v for k, v in kit["profiles"]["workspace"].items() if k != "credential"}
    worker = kit["workers"]["agent-workspace"]
    # What this host has: a bind missing here would stop the unit before it started.
    read_only = [path for path in worker["read_only"] if os.path.exists(path)]
    env = {k: v for k, v in worker["env"].items() if k.startswith(("SSL_", "UV_"))}
    return {
        "profile": profile,
        "workers": {
            name: {
                "argv": ["/usr/bin/python3", "-I", "-c", script],
                "profiles": ["probe-workspace"],
                "read_only": read_only,
                "env": env,
            }
            for name, script in (
                ("workspace-probe", WORKSPACE_PROBE),
                ("workspace-tools", WORKSPACE_TOOLS),
            )
        },
    }


def config() -> dict[str, Any]:
    small = {
        "memory_mb": 64,
        "cpu_percent": 50,
        "tasks": 8,
        "wall_seconds": 20,
        "scratch_mb": 1,
        "output_kb": 16,
    }
    space = workspace_profile()
    return {
        "profiles": {
            "probe-none": small | {"network": {"policy": "none"}},
            "probe-allow": small
            | {
                "network": {
                    "policy": "allow_list",
                    "proxy": "127.0.10.1:3128",
                    "hosts": ["example.org"],
                }
            },
            "probe-workspace": space["profile"],
        },
        "workers": {
            "probe": {
                "argv": ["/usr/bin/python3", "-I", "-c", PROBE],
                "profiles": ["probe-none", "probe-allow"],
            },
            **space["workers"],
        },
    }


pytestmark = pytest.mark.skipif(
    os.environ.get("CARDEA_CONFINED_DEBIAN") != "1" or platform.system() != "Linux",
    reason="Debian host enforcement probes; set CARDEA_CONFINED_DEBIAN=1 on the M2 guest",
)


def probe(profile: str, name: str) -> dict[str, Any]:
    from cardea.hosts.debian import DebianHost

    host = DebianHost()
    host.probe()
    workers = Workers(host)
    workers.require(profile, "probe")
    return asyncio.run(
        workers.run(
            uuid.uuid4().hex,
            {"arguments": {"probe": name}},
            profile=profile,
            worker="probe",
            deadline=time.time() + 15,
        )
    )


def test_memory_cap_kills_the_worker_and_reports_it() -> None:
    with pytest.raises(WorkerFailed) as killed:
        probe("probe-none", "memory")
    assert killed.value.code == "worker_memory_limit"


def test_network_none_denies_every_connection() -> None:
    result = probe("probe-none", "network")
    assert result["1.1.1.1"] != "connected" and result["127.0.0.1"] != "connected"
    assert result["dns"] != "resolved"


def test_allow_list_reaches_only_the_proxy_and_allowed_hosts() -> None:
    direct = probe("probe-allow", "network")
    assert direct["1.1.1.1"] != "connected" and direct["127.0.0.1"] != "connected"
    proxied = probe("probe-allow", "proxy")
    assert " 200" in proxied["example.org:443"]
    assert " 200" not in proxied["example.com:443"]


def test_worker_cannot_see_the_store_or_host_configuration() -> None:
    seen = probe("probe-none", "store")
    assert not any(seen.values()), seen


# The workspace profile (ADR-042): the kit's own profile, relay, proxy rules and bridges.
WORKSPACE = pytest.mark.skipif(
    os.environ.get("CARDEA_WORKSPACE_DEBIAN") != "1",
    reason="needs experiments/workspace-boundary-fit/host-setup.sh; set CARDEA_WORKSPACE_DEBIAN=1",
)
FIXTURE = {
    "pyproject.toml": (
        '[project]\nname = "fixture"\nversion = "0"\nrequires-python = ">=3.11"\n'
        'dependencies = ["six==1.16.0"]\n'
    ),
    "test_fixture.py": (
        "import unittest\n\nimport six\n\n\nclass Fixture(unittest.TestCase):\n"
        "    def test_six(self):\n        self.assertEqual(six.__version__, '1.16.0')\n"
        "        print('fixture ran in the workspace')\n"
    ),
    "Makefile": (
        "test:\n\tuv sync --python /usr/bin/python3 --no-progress\n"
        "\tuv run --no-progress python -m unittest -v\n"
    ),
}
SITE = {
    "index.html": "<!doctype html><title>fixture</title><h1>preview fixture</h1>",
    "cardea-preview.json": json.dumps(
        {
            "servers": {
                "site": {
                    "command": [
                        "{python}",
                        "-m",
                        "http.server",
                        "{port}",
                        "--bind",
                        "127.0.0.1",
                        "--directory",
                        "{root}",
                    ],
                    "ready": "/",
                    "routes": ["/"],
                }
            }
        }
    ),
}


def inside_workspace(
    name: str, worker: str = "workspace-probe", agent: str = "eng.dev.0", **arguments: Any
) -> dict[str, Any]:
    """One probe in a `probe-workspace` unit, with the run's tool endpoint listening on the
    Unix socket the helper binds into it, as the kernel does for a session."""
    from cardea.hosts.debian import DebianHost

    host = DebianHost()
    host.probe()
    workers = Workers(host)
    workers.require("probe-workspace", worker)
    job = uuid.uuid4().hex

    async def no_call(*_: Any) -> Any:
        raise AssertionError("no tool is called")

    async def upload(content: bytes) -> dict[str, Any]:
        return {"name": "change.bundle", "bytes": len(content)}

    with ToolEndpoint(
        [],
        no_call,
        launcher.ENDPOINT_ADDRESS,
        upload=upload,
        socket=launcher.endpoint_socket(job),
    ) as endpoint:
        arguments = {
            "probe": name,
            "host": launcher.ENDPOINT_ADDRESS,
            "port": launcher.ENDPOINT_PORT,
            "token": endpoint.token,
            **arguments,
        }
        return asyncio.run(
            workers.run(
                job,
                {"arguments": arguments},
                profile="probe-workspace",
                worker=worker,
                deadline=time.time() + 300,
                agent=agent,
            )
        )


@WORKSPACE
def test_a_workspace_has_its_own_loopback_and_no_route_to_the_host() -> None:
    """Acceptance 1: it serves and connects on its own 127.0.0.1; the host's loopback, the
    squid port of another profile, the workspace's own squid port and the internet are
    unreachable, and `lo` is the namespace's only interface."""
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        threading.Thread(target=lambda: listener.accept(), daemon=True).start()
        seen = inside_workspace("loopback", host_port=listener.getsockname()[1])
    assert seen["own"] == "hello" and seen["interfaces"] == ["lo"], seen
    for target in ("host_listener", "other_profile_squid", "squid_direct", "internet"):
        assert seen[target] != "connected", (target, seen)


@WORKSPACE
def test_the_tool_endpoint_is_reached_through_its_socket_and_needs_the_token() -> None:
    seen = inside_workspace("endpoint")
    assert seen["without_token"] == 401 and seen["with_token"] == 200, seen
    assert seen["upload"] == 201, seen  # what `cardea-change` does, with no proxy
    assert seen["wrong_port"] != "connected"  # only the endpoint's port is bridged


@WORKSPACE
def test_the_proxy_allows_the_model_api_and_registries_and_nothing_else() -> None:
    """Acceptance 2, the network half: allowed hosts connect, any other host is refused."""
    # The addresses of allowed names, as a client could send them instead of the names.
    addresses = [f"{socket.gethostbyname(name)}:443" for name in ("pypi.org", "api.anthropic.com")]
    seen = inside_workspace("proxy", addresses=addresses)
    for allowed in ("pypi.org:443", "files.pythonhosted.org:443", "api.anthropic.com:443"):
        assert " 200" in seen[allowed], (allowed, seen)
    assert " 200" not in seen["example.com:443"] and "403" in seen["example.com:443"], seen
    for address in addresses:
        assert " 200" not in seen[address] and "403" in seen[address], (address, seen)
    assert seen["registries"] == "pypi.org,files.pythonhosted.org"


@WORKSPACE
def test_a_fixture_project_installs_and_its_make_test_runs_in_the_workspace() -> None:
    """Acceptance 2 and 3: `uv sync` from PyPI through the proxy, then `make test`, whose
    output the session reads in the same call; the packages land in the persistent cache."""
    seen = inside_workspace("fixture", "workspace-tools", files=FIXTURE)
    assert seen["returncode"] == 0, seen
    assert "fixture ran in the workspace" in seen["output"] and seen["cache"] > 0, seen


@WORKSPACE
def test_each_agent_has_a_cache_of_its_own_and_none_is_the_gates() -> None:
    """ADR-042: a cache is code the next job runs, so what one agent leaves in it must not
    reach another agent's sandbox, and `env.try`'s cache is never any of theirs."""
    mine, other = (f"test-{uuid.uuid4().hex[:8]}" for _ in range(2))
    first = inside_workspace("cache", "workspace-tools", agent=mine, plant="planted by me")
    assert first["before"] == []
    # The same principal finds its own file again; another sees an empty cache.
    assert inside_workspace("cache", "workspace-tools", agent=mine, plant="")["before"] == [
        "planted"
    ]
    assert inside_workspace("cache", "workspace-tools", agent=other, plant="")["before"] == []
    base = launcher.CACHE_ROOT / "workspace"
    assert (base / mine).is_dir() and (base / other).is_dir()
    assert stat.S_IMODE(base.stat().st_mode) == 0o711 and not (base / "planted").exists()
    assert launcher.CACHE_ROOT / "try" not in (base / mine).parents


def as_root(*argv: str) -> None:
    """A command as root, on a disposable host with passwordless sudo (as the setup script uses)."""
    if subprocess.run(["sudo", "-n", "true"], check=False).returncode:
        pytest.skip("needs passwordless sudo on a disposable host")
    subprocess.run(["sudo", "-n", *argv], check=True)


@WORKSPACE
def test_the_caches_are_on_a_filesystem_of_their_own() -> None:
    """ADR-042: agents fill caches, and the disk under the kernel's store must not be the one
    they fill."""
    assert os.path.ismount(launcher.CACHE_ROOT)
    assert launcher.CACHE_ROOT.stat().st_dev != launcher.ROOT.stat().st_dev
    assert shutil.disk_usage(launcher.CACHE_ROOT).total < shutil.disk_usage(launcher.ROOT).total


@WORKSPACE
def test_a_full_cache_filesystem_refuses_a_cache_job_until_there_is_room_again() -> None:
    filler = launcher.CACHE_ROOT / "filler"
    usage = shutil.disk_usage(launcher.CACHE_ROOT)
    agent = f"test-{uuid.uuid4().hex[:8]}"
    inside_workspace("cache", "workspace-tools", agent=agent, plant="mine")
    try:
        # Past nine tenths used: this agent's own cache is reset, and that is not enough.
        as_root("fallocate", "-l", str(int(usage.total * 0.95) - usage.used), str(filler))
        with pytest.raises(OperationRejected, match="cache_full"):
            inside_workspace("cache", "workspace-tools", agent=agent, plant="")
        assert not (launcher.CACHE_ROOT / "workspace" / agent).exists()
    finally:
        as_root("rm", "-f", str(filler))
    again = inside_workspace("cache", "workspace-tools", agent=agent, plant="")
    assert again["before"] == []  # started empty, as a reset cache does


@WORKSPACE
def test_without_the_caches_filesystem_a_per_agent_job_is_refused_not_run_on_the_shared_disk() -> (
    None
):
    unit = "var-lib-cardea\\x2dhost-cache.mount"
    as_root("systemctl", "stop", unit)
    try:
        assert not os.path.ismount(launcher.CACHE_ROOT)
        with pytest.raises(OperationRejected, match="cache_unavailable"):
            inside_workspace("cache", "workspace-tools", agent="eng.dev.0", plant="")
        # Nothing was written to the directory the mount hides.
        assert not (launcher.CACHE_ROOT / "workspace").exists()
    finally:
        as_root("systemctl", "start", unit)
    assert inside_workspace("cache", "workspace-tools", agent="eng.dev.0", plant="") is not None


@WORKSPACE
def test_the_preview_server_starts_and_is_shot_inside_the_workspace() -> None:
    """Acceptance 8: `cardea-preview serve` answers on the workspace's own 127.0.0.1 and,
    where Chromium is installed, `shot` writes a PNG."""
    browser = shutil.which("chromium") is not None
    seen = inside_workspace(
        "preview", "workspace-tools", tool=str(PREVIEW_TOOL), files=SITE, shoot=browser
    )
    assert seen["serve"][0] == 0, seen
    if browser:
        assert seen["shot"][0] == 0 and seen["png"][0] == "89504e470d0a1a0a", seen
    else:
        pytest.skip("Chromium is not installed; the server started, the shot was not run")


if __name__ == "__main__":
    print(json.dumps(config(), indent=2))
