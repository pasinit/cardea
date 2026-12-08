# ADR-042: Trust at the Workspace Boundary

- **Date / owner / milestones:** 2026-12-08; runtime, host-execution and service maintainers. Amends the workspace of [ADR-037](037-coding-and-vcs-operations.md#amendment-2026-11-24-the-agents-own-workspace) (2026-11-24) and its UI preview (2026-12-05), the `session` worker profile of [ADR-028](028-configurable-worker-profiles.md), and the export of [ADR-041](041-receipt-trace-export-and-gate-judges.md). Part of the swarm direction: a broad objective in, a swarm executes on trusted and observable primitives, and the result must be at least as good as one Claude Code session.
- **Status:** selected. Implementation and verification are tracked in [Implementation status](#implementation-status).
- **Affected components:** [agent runtime](../components/agent-runtime.md), [Debian host](../components/debian-host.md), [operation broker](../components/operation-broker.md).

## Requirement

A member with a workspace is one Claude Code session that edits and commits in its own checkout (ADR-037, 2026-11-24). It still cannot run the repository's own checks: it has no package index, its sandbox cannot use its own `127.0.0.1`, and its unit is sized for the session alone (768 MiB). Every test is therefore an `env.try` operation: commit, upload the change, start a throwaway environment, read a receipt. On one team host that loop cost minutes per round, and most rounds became new runs. A single Claude Code session on a laptop runs `make test` in seconds. The swarm cannot beat that session while its inner loop pays a receipt per test.

**Trust at the boundary** means:

1. **Inside the workspace, everything is free.** The session runs the repository's own lint, type check, tests, build and preview inside its sandbox and reads the results in the same turn. Nothing it runs there needs an operation, a grant or a receipt.
2. **Leaving the workspace is an operation.** Effects that leave it stay installed operations with receipts, idempotency scopes and reconcilers, as today: pushing a branch, opening, commenting on, reviewing and merging a change, email, deploys, spending. The session holds no credential for any of them.
3. **The workspace's own results are its claim, not evidence.** The merge gate still needs a passing `env.try` receipt for the merged head (ADR-037). An agent's own test run never satisfies a gate.
4. **Free, but never unobserved.** Every command the session runs in its workspace is recorded by Cardea, outside the agent's control: the tool, its input, whether it failed, its exit code where the tool reports one, duration, output size and digest. Records are linked to the run and exported beside the receipts (ADR-041), so judges can score them. Host-owner rules flag commands (for example a read of a credential path, or a push attempt). Flags are observations: nothing is blocked (owner, 2026-12-08; blocking rules may come later).
5. **Confinement does not weaken.** The sandbox reaches only:
   - its own private loopback, where its test servers and preview listen;
   - the kernel's tool endpoint for this attempt;
   - the egress proxy, which allows only the model API and the package registries the host owner lists.

   It still has no route to other listeners on the host, no repository-host credential, and no network beyond those.

**Trust boundary.** The repository's content, the agent and its commands are untrusted. They can change files in the scratch workspace, use its private loopback, download packages from allowed registries, and call the tool endpoint with the attempt's token. They cannot reach the host's loopback, other workers or the kernel store, and cannot push. Command records are produced by the session worker, which shares the sandbox's user. A hostile agent could add noise to its own records; it cannot remove or reorder records the kernel already holds, and it cannot stop the worker from recording a tool call that the harness made.

**Recovery.** Unchanged from ADR-037: the workspace ends with the attempt, and nothing outside it changed until an operation ran. Command records the kernel received before a crash stay.

**Acceptance tests.**
1. In the workspace profile, the session's shell can start a server on `127.0.0.1:<port>` and connect to it; it cannot connect to a listener on the host's loopback (for example the squid port of another profile or the kernel's own port).
2. `uv sync` (or `pip install`) of a fixture project succeeds through the proxy from an allowed registry, and a request to a host that is not listed is refused.
3. A fixture repository's `make test` runs inside the workspace, and the session sees its output in the same session.
4. The merge gate is unchanged: a merge without a passing `env.try` receipt for the head is refused even when the workspace ran the tests.
5. Every tool call of a workspace session produces one command record, in order, with tool, input, failure flag, duration, output digest and size; a failing `Bash` command records its exit code.
6. A rule that matches `/run/cardea/credential` flags a command that reads it; the command still runs.
7. Command records are exported as spans with the run's dimensions when export is enabled, and never contain more than the configured content cap.
8. The preview server (`cardea-preview serve`) starts and is shot inside the workspace profile.

## Candidates and primary evidence

Checked 2026-12-08.

### Network for a sandbox with its own loopback and a proxy

The existing `session` unit shares the host's network namespace and filters addresses with systemd's `IPAddressAllow` (the proxy's `/32` and `127.0.11.1`). That keeps it off the host's other listeners, but it also takes away the sandbox's own `127.0.0.1`, which tests and the preview need. ADR-028 rejects allowing `127.0.0.1` because that would reach every listener on the host.

| Candidate | What it offers | Fit |
|---|---|---|
| [bubblewrap](https://github.com/containers/bubblewrap) `--unshare-net` (Debian 13 `bubblewrap` 0.11.x, LGPL-2.0+; already used by ADR-028) | A new network namespace whose only interface is its own `lo`, brought up by bwrap. | **Selected** for the private loopback. Nothing outside the namespace is reachable at all, so it needs a way to the proxy and the tool endpoint. |
| Unix-socket bridges: [socat](http://www.dest-unreach.org/socat/) (Debian `socat` 1.8.x, GPL-2.0) inside the namespace, and [`systemd-socket-proxyd`](https://www.freedesktop.org/software/systemd/man/latest/systemd-socket-proxyd.html) (part of systemd, LGPL-2.1+) on the host | A Unix socket is a file, so a bind mount carries it into the namespace. Inside, `socat TCP-LISTEN:<port>,bind=127.0.0.1,fork UNIX-CONNECT:<socket>` makes the proxy and the endpoint appear on the sandbox's own loopback. On the host, a socket-activated `systemd-socket-proxyd` relays the Unix socket to squid's TCP port. | **Selected.** The same pattern as sandbox-runtime's (next row). Both pieces are Debian packages. |
| Anthropic's [sandbox-runtime](https://github.com/anthropic-experimental/sandbox-runtime) v0.0.83 (2026-11-13, Apache-2.0, pre-1.0), the sandbox of Claude Code's own Linux sandbox | Its README says that on Linux "the network namespace of the sandboxed process is removed entirely, so all network traffic must go through the proxies running on the host (listening on Unix sockets that are bind-mounted into the sandbox)", with `socat` inside to bridge them, and that `allowLocalBinding` is ignored on Linux because "the sandbox has its own network namespace, whose loopback is always usable and is not the host's". | **The same pattern as ours; the tool itself is not adopted.** It is pre-1.0, needs Node (22.12 or later) or Bun on the host, and would duplicate what the launcher already does around the sandbox: a systemd unit with limits, credentials, staged inputs, a fixed command line and cleanup. It is evidence that the design is sound, not a dependency. |
| [slirp4netns](https://github.com/rootless-containers/slirp4netns) / [pasta](https://passt.top/) | A user-mode TCP/IP stack that gives a namespace outbound connectivity. | **Not selected.** They give the namespace general outbound access that would then have to be filtered again; the bridges give it exactly two destinations. |
| Allow `127.0.0.1` in `IPAddressAllow` | Shares the host's loopback with the sandbox. | **Rejected** (ADR-028): every listener on the host becomes reachable. |
| Keep tests in `env.try` only | No change. | **Rejected** by the finding above; `env.try` stays the gate. |

### Packages inside the sandbox

| Candidate | Fit |
|---|---|
| Squid allow-list of registries (`registries` in the profile, CONNECT to port 443 only; already used by the `coding` profile, ADR-037 question 8) | **Selected.** Already deployed and tested; per-profile hostnames. Every `dstdomain` list has `-n` (kit files and `egress_rules`): without it squid looks up the name of an IP address in a request and may match that against the list, so a `CONNECT <ip>:443` could pass for a host the profile does not name (squid.conf documents the reverse lookup). With it, the address of an allowed name is refused (checked on Debian 13 for `pypi.org` and `api.anthropic.com` on the workspace port). |
| A persistent [uv cache](https://docs.astral.sh/uv/concepts/cache/) mounted read-write into the unit, **one for each agent principal** (`/var/lib/cardea-host/cache/workspace/<agent id>`, the size cap and reset of the `try` profile's cache) | **Selected.** Makes repeated installs fast. uv's cache is built for concurrent readers and writers, but its documentation also says "it's never safe to modify the cache directly", and a read-only cache is not supported ([uv#15934](https://github.com/astral-sh/uv/issues/15934), open). A cache is code the next job runs: one writable cache shared between workspaces would let one agent leave a modified wheel that another agent, possibly another owner's, then installs and runs. Each principal's cache is bound only into its own sandbox, so what an agent leaves is what its own later runs find. It is never `try`'s cache, because `env.try` is the trusted gate: the helper refuses a workers file in which another profile names a per-agent profile's cache. `UV_LINK_MODE=copy` is set, since the cache (the host's disk) and the virtualenv (the unit's tmpfs) are on different filesystems. **The caches' disk.** A job can fill its cache before the next start's cap applies, and a full disk under `/var/lib/cardea` crash-loops the kernel (an earlier full-disk incident did). So `/var/lib/cardea-host/cache` is a filesystem of fixed size of its own (a sparse ext4 image, `setup.cache_size_gib`, 16 by default, mounted by a systemd mount unit), the most agents can take from the disk. The helper refuses a per-agent cache job unless it is mounted (`cache_unavailable`; the host owner's `allow_shared_disk_cache` is for development hosts), refuses any cache job once it is more than 90% used after resetting that job's own cache (`cache_full`), and removes per-agent caches unused for 30 days, at most four at each start. |
| [devpi](https://github.com/devpi/devpi) (PyPI caching proxy), [Verdaccio](https://verdaccio.org/) (npm) | **Not needed now.** A host-wide package mirror is a deployment choice the squid allow-list does not rule out; revisit when registries are unreachable or rate-limited. |

### Recording commands

| Candidate | Fit |
|---|---|
| [Claude Agent SDK hooks](https://docs.claude.com/en/docs/claude-code/sdk/sdk-python) (`claude-agent-sdk` 0.2.163, pinned): `PreToolUse`, `PostToolUse` and `PostToolUseFailure` as Python callbacks given in `ClaudeAgentOptions.hooks` | **Selected.** The callbacks run in the session worker's process, called by the SDK over its control protocol, not as commands in the agent's shell. With `setting_sources=[]` the repository's own settings and hooks are not loaded, so it cannot disable them. Each callback gets the tool name, input, response and `tool_use_id`. |
| Claude Code's [OpenTelemetry monitoring](https://docs.claude.com/en/docs/claude-code/monitoring-usage) (`CLAUDE_CODE_ENABLE_TELEMETRY`, `claude_code.tool_result` events) | **Not selected.** It emits from the CLI process inside the sandbox to an OTLP endpoint, which the sandbox would need to reach, and its event attributes are documented for usage monitoring, not as a per-command audit record. The SDK hooks give the same facts without a new network path. |
| Shell auditing (`auditd`, `execsnoop`) | **Rejected.** Needs privileges the worker does not have, and records every process, not the agent's tool calls. |
| Export: the ADR-041 exporter (OpenTelemetry OTLP/HTTP to MLflow) | **Reused.** A command is exported as an `execute_tool` span with the run's dimensions, one trace per command so a judge scores it like a receipt. |

## Decision

1. **A `workspace` network policy for the session unit.** A run with a workspace runs in a session profile whose network policy is `workspace`:
   - the unit runs in a network namespace with only its own loopback and no route out, so it needs no address allow-list for the proxy. As implemented that namespace is the unit's own (`PrivateNetwork=yes`, as the `loopback` policy has it) and not bwrap's `--unshare-net`: see [Implementation status](#implementation-status);
   - the launcher bind-mounts two Unix sockets: the profile's proxy relay and the attempt's tool endpoint;
   - a small start-up wrapper inside the sandbox starts `socat` bridges: the proxy on `127.0.0.1:3128` (`HTTPS_PROXY`/`HTTP_PROXY` point at it) and the endpoint on `127.0.11.1:<port>` (so `ANTHROPIC_BASE_URL`, MCP and `cardea-change` keep their URLs);
   - on the host, a socket-activated `systemd-socket-proxyd` unit per proxied profile relays the proxy socket to squid; the tool endpoint also listens on a per-attempt Unix socket.

   The `model_api_only`, `allow_list` and `loopback` policies are unchanged; profiles without a workspace keep them.
2. **A workspace-sized profile.** The small-host kit adds `workspace`: memory 3072 MiB, 2 CPUs, 512 tasks, 2048 MiB scratch, wall time 3600 s, the `try` profile's toolchain on `PATH`, a persistent uv cache for each agent principal (never the `try` profile's) on a filesystem of fixed size of its own, and `registries` for PyPI. Host owners resize it; the team kit points its workspace pools at it. A host with less memory keeps `session`, and its members test through `env.try` as before.
3. **Command records.** The session worker registers SDK hooks for every tool:
   - `PreToolUse` notes the start time by `tool_use_id`;
   - `PostToolUse` and `PostToolUseFailure` produce a record: `seq` (assigned by the kernel), `tool`, `input` (the command for `Bash`, the path for file tools; at most 2 KiB, with a truncation flag), `failed`, `exit_code` (parsed from the `Bash` response when present), `duration_ms`, `output_bytes`, `output_sha256`;
   - the worker sends records in batches to the attempt's tool endpoint (`POST /commands`, bearer token, at most 256 records and 256 KiB per batch, and at most 10,000 records per attempt). The kernel stores them in a new `run_commands` table under the attempt's lease and assigns the sequence and receive time.
   - The in-process (unconfined) session path records the same way.
4. **Flags, not blocks.** `ServiceConfig.command_rules` lists host-owner rules: a name and a regular expression (Python `re`, at most 512 characters, compiled at start) over a tool name and its input. The kernel evaluates them when it stores a record and writes the matching names to the record's `flags`. Nothing is refused. The run view shows the records and their flags.
5. **Export.** When receipt export is on, the exporter also exports command records: one `execute_tool <tool>` span each, trace and span IDs derived from `(task, seq)`, the run's dimensions (`cardea.agent.id`, `group`, `pool`, `harness`, `model`, `instructions.digest`), `cardea.command.flags` and `cardea.command.failed`; the input and an output digest are content, sent only with `include_content`. It uses the same cursor discipline as receipts, keyed separately.
6. **The team kit's loop changes.** Workspace members test in the workspace (`make test-changed`, the repository's lint and type check, `cardea-preview`) and call `env.try` once on the head they intend to push for review and once on the head they merge. The merge gate does not change.

## Integration

- **Authority.** No new grant: the workspace already needs `repo:<alias>` grants. Recording and rules add no authority, and a flag changes nothing.
- **State ownership.** The kernel owns command records, under the attempt's lease like uploaded changes.
- **Compatibility.** Additive. The `workspace` policy is opt-in per profile. Without command rules, records carry no flags. Without export, records stay in the kernel store with the run.
- **Operational cost.** Per workspace: two socat processes (a few MiB), the larger memory limit, and the agent's cache on disk (at most 3 GiB for each agent, which then starts over empty, on the caches' own filesystem; an agent's cache unused for 30 days is removed). A job can still fill that filesystem during its run: the next cache job is then refused (`cache_full`) until space is freed, `env.try`'s included, which shares it. On the host: one `systemd-socket-proxyd` per proxied profile, started on demand. Command records: one row per tool call, bounded per attempt.
- **Dependencies.** Debian `socat` (new in the kit's package list). `systemd-socket-proxyd` ships with systemd.
- **Retention.** Command records are kept with the run's other evidence and follow the store's retention.

## Limits

- **Not a gate.** Tests the agent runs in its workspace are its own claim. `env.try` remains the one recorded test path for review and merge.
- **Recording covers tool calls.** A `Bash` command that starts background processes is one record; what those processes do later is not recorded separately.
- **Exit codes are as the harness reports them.** Where the SDK's response does not carry an exit code, the record has only `failed`.
- **Memory.** A workspace that runs tests needs about four times the session's memory; a small host runs fewer workspace sessions at once.

## Implementation status

- **Selected:** this decision.
- **Implemented (2026-12-08):** decision items 1, 2 and 6. Items 3, 4 and 5 (command records, flags, export) are separate work and are not part of this status.
  - **Policy.** `workspace` is a network policy of `cardea.hosts.launcher`: profile keys `policy`, `proxy`, `hosts`, `relay` and optional `registries`, validated with the other policies; its egress rules are rendered like those of any proxied profile. The unit has its own namespace (`PrivateNetwork=yes`, `IPAddressAllow=localhost` as a second fence) and the helper binds two sockets into it read-only: the profile's `relay` at `/run/cardea/proxy.sock` and the attempt's endpoint at `/run/cardea/endpoint.sock`. A start-up wrapper (`launcher.BRIDGE_SCRIPT`) starts the two `socat` bridges, waits until both listen (it reads `/proc/net/tcp`, so it opens no connection), and `exec`s the worker: the proxy at `127.0.0.1:3128` (`HTTPS_PROXY`, `HTTP_PROXY`), the endpoint at `127.0.11.1:18211`. The unit's environment also carries `NO_PROXY=127.0.0.1,127.0.11.1,localhost` and `CARDEA_NETWORK=workspace`.
  - **Tool endpoint.** `ToolEndpoint(socket=...)` listens on `<spool>/.endpoints/<job>.sock` (`/var/lib/cardea-host/.endpoints`, the kernel's own and `0700`, made by the helper) and not on TCP, with the same bearer token and routes. The socket is bound in a private directory and renamed into place, so it is owner-only from its first moment. The kernel can rewrite that path at any moment, and the unit's bubblewrap would open whatever it finds there as the worker account (a link would bind any file the account can read; a second name for an inode the kernel chose would be re-owned by the helper's `chown`). So the helper checks early (a socket, owned by the kernel's uid, owner-only, one name; the relay a socket owned by root and not world-writable) only to refuse early, then, after staging, **renames the socket into the job's staging directory, which only root can write, and checks what it moved there** (the same test), hands that to the worker account, confirms it is still the inode it checked and has the unit bind it from there. A swap at any step is refused where it can do nothing. The directory is in the spool, not under `/run`: the helper runs in the kernel unit's mount namespace, where `/run` is read-only and a `RuntimeDirectory` is a mount of its own, so a socket cannot be renamed out of it (`EXDEV`, observed on Debian 13). The spool is already writable there (`ReadWritePaths=/var/lib/cardea-host`), so no drop-in is needed.
  - **Selection.** A run with a workspace runs under `agent_session.workspace_profile` and `workspace_worker` (or the registry entry's `confined.workspace`) when set; a run without a workspace, and a host that sets neither, keep the `session` profile. The attempt names its endpoint socket from the job id, so the helper finds it without any caller-given path.
  - **Cache.** A profile with `cache_per_agent` (needs `cache`) keeps `cache/<cache>/<agent id>` for each agent principal. The kernel tells the helper whose in the start request (`agent`, from the attempt's `agent_id`; the worker is not told); the helper refuses a start without a well-formed one (`invalid_agent`: one directory name, never `.` or `..`) and a principal sent to a profile without the option (`agent_not_allowed`). The directory above the agents' is root's, `0711`; each agent's is the worker account's, `0700`, bound at `/cache` in that agent's unit only. The size cap and reset are `try`'s. A workers file in which another profile names the same cache is refused as a whole, so `try`'s cache cannot be one of theirs.
  - **Kit.** Profile `workspace` and worker `agent-workspace` (memory 3072 MiB, 2 CPUs, 512 tasks, 2048 MiB scratch, wall 3600 s, a cache for each agent principal under `cache/workspace/<agent id>` (`cache_per_agent`), registries `pypi.org` and `files.pythonhosted.org`, the model API and the `claude` credential as in `session`, the `try` toolchain and the CA bundle bound read-only); squid port `127.0.10.8` with its rules; the socket-activated relay `cardea-proxy-workspace.socket` and `.service` (`systemd-socket-proxyd`, a 5-minute idle exit, `IPAddressAllow` for the squid address only); `socat` in the team kit's package list. The session's shell has the repositories' toolchain image first on `PATH`, as `env.try` has, and the profile's `uv` and `mypy` cache variables.
  - **Team kit.** With `workspace_roles` and `workspace_checks` (default true), `teamsetup` installs the relay units, the drop-in and the kernel configuration, requires the profile and worker in the workers file, and the instructions of `dev` and `ux` change as decision 6 says. `workspace_checks: false` keeps a host on `session` and the old env.try loop.
- **Deviation from the text above, and why.** The ADR planned bwrap's `--unshare-net` with `PrivateNetwork` off. In the launcher's unit (`RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6`), bwrap fails at start with `loopback: Failed to create NETLINK_ROUTE socket: Address family not supported by protocol`, because bwrap brings its namespace's `lo` up over netlink (observed on Debian 13, below). Allowing `AF_NETLINK` would loosen the one fence the `loopback` policy documents. The unit's own namespace has `lo` up already (systemd does it) and is the same isolation: the sandbox sees only `lo`, no route out. Both variants were run in the same unit; the one chosen needs no extra address family.
- **Changes after review (2026-12-08).** (1) The endpoint socket is moved into the job's root-owned staging before it is trusted, as the Tool endpoint item above says; the socket directory moved from `/run/cardea-endpoints` into the spool for that reason, which removes the kernel drop-in. (2) The caches are on a filesystem of fixed size of their own, with the refusals and the 30-day removal described in the packages row. (3) Every squid `dstdomain` has `-n`.
- **Not done here.** The real session path (the Claude Code CLI with its credential, through the relay to the model API) was not run: the throwaway VM has no model credential. The probes ran in the same unit, with the same profile, relay, bridges and endpoint, and fixed commands in place of the model's.
- **Verified on Debian:** [Verification](#verification).

## Verification

2026-12-08, throwaway Debian 13.7 arm64 VM: kernel 6.12.115+deb13.1-cloud-arm64, systemd 257.13-1~deb13u1, bubblewrap 0.12.0-1~deb13u1, socat 1.8.0.3-1+deb13u1, squid 6.13-2+deb13u4, Python 3.13.5, uv 0.13.7 (pinned as in the toolchain build), Chromium 156.0.8078.129. Installed by `experiments/workspace-boundary-fit/host-setup.sh` from the kit's own files (squid configuration, relay units, profile); the root helper from this source tree, called through `sudo` by an unprivileged account that plays the kernel; the tool endpoint a real `ToolEndpoint` on its socket. Evidence: [workspace-boundary-launcher-evidence-2026-12-08.json](workspace-boundary-launcher-evidence-2026-12-08.json); `tests/hosts/test_confined_debian.py` with `CARDEA_CONFINED_DEBIAN=1 CARDEA_WORKSPACE_DEBIAN=1`.

| Acceptance | Result |
|---|---|
| 1. Own loopback; no host loopback | A server on the unit's `127.0.0.1` answers; `lo` is the only interface; a listener on the host's `127.0.0.1`, another profile's squid port (`127.0.10.1:3128`), the workspace's own squid port (`127.0.10.8:3128`) and `1.1.1.1:443` all fail. The old `session` unit's own `127.0.0.1` times out, which is why preview and test servers could not run there. |
| 2. Install through the proxy | `uv sync` of a fixture project (`six==1.16.0`) through the relay and squid succeeds from `pypi.org` and `files.pythonhosted.org`, and fills that agent's cache; `CONNECT` to `api.anthropic.com` is allowed and `example.com` gets `403`. |
| 3. `make test` in the workspace | The fixture's `make test` (`uv sync`, `uv run python -m unittest`) exits 0 and its output returns in the same call. |
| 4. Gate unchanged | Portable: `test_a_workspaces_own_test_run_never_satisfies_the_merge_gate`. |
| 8. Preview | `cardea-preview serve` starts a server on the unit's loopback and `shot` writes a PNG (Chromium peak 177 MiB). |

After the review changes, on the same VM: the caches' filesystem is a sparse 2 GiB ext4 image on a loop device at `/var/lib/cardea-host/cache`, a different device from the spool, and a mount made after a unit started is seen by that unit; with it filled past 90% a per-agent job is refused `cache_full` (the agent's own cache is reset first) and runs again once the space is freed; with it unmounted the job is refused `cache_unavailable` and nothing is written to the directory the mount hides; `CONNECT <address>:443` for the addresses of `pypi.org` and `api.anthropic.com` is refused with 403 on the workspace port, as is `example.com`. The endpoint socket is renamed into the job's staging and bound from there (the kernel's directory is empty after each job).

Also observed: a file one principal leaves in its cache is found by its next run and is not in another principal's, whose cache is a directory of its own (`cache/workspace/<agent id>`, `0700` under a root-owned `0711` directory); two workspace units, for two principals, ran the fixture at once against one relay and one squid port, and both passed; the endpoint answers over the bridge with the token (`401` without it, `200` with it) and takes an upload as `cardea-change` sends it (`201`); the bridges and units are gone after each job; the endpoint sockets are removed with the attempt. In the same unit, `--unshare-net` fails as described above, and the unit's own namespace works.

Not run on Debian: `test_allow_list_reaches_only_the_proxy_and_allowed_hosts`, an older probe that needs a proxy on `127.0.10.1:3128` allowing `example.org`; the kit's squid file allows `www.example.org` there, so it fails on this host and is not affected by this work.

## Revisit

- If the agent's in-workspace results prove reliable enough to replace `env.try` for some scenarios, record that as a separate decision with evidence; this one keeps the gate.
- If owners want blocking rules, add them as a `PreToolUse` deny with the same rule language, and record which rules may block.
- If a registry is unreachable or rate-limited from team hosts, add a caching mirror (devpi, Verdaccio) behind the same allow-list.
