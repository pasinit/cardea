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
| Unix-socket bridges: [socat](http://www.dest-unreach.org/socat/) (Debian `socat` 1.8.x, GPL-2.0) inside the namespace, and [`systemd-socket-proxyd`](https://www.freedesktop.org/software/systemd/man/latest/systemd-socket-proxyd.html) (part of systemd, LGPL-2.1+) on the host | A Unix socket is a file, so a bind mount carries it into the namespace. Inside, `socat TCP-LISTEN:<port>,bind=127.0.0.1,fork UNIX-CONNECT:<socket>` makes the proxy and the endpoint appear on the sandbox's own loopback. On the host, a socket-activated `systemd-socket-proxyd` relays the Unix socket to squid's TCP port. | **Selected.** This is the pattern Anthropic's [sandbox-runtime](https://github.com/anthropic-experimental/sandbox-runtime) (Apache-2.0) uses for Claude Code's own Linux sandbox: bwrap with `--unshare-net`, and socat bridges to a proxy outside. Both pieces are Debian packages. |
| [slirp4netns](https://github.com/rootless-containers/slirp4netns) / [pasta](https://passt.top/) | A user-mode TCP/IP stack that gives a namespace outbound connectivity. | **Not selected.** They give the namespace general outbound access that would then have to be filtered again; the bridges give it exactly two destinations. |
| Allow `127.0.0.1` in `IPAddressAllow` | Shares the host's loopback with the sandbox. | **Rejected** (ADR-028): every listener on the host becomes reachable. |
| Keep tests in `env.try` only | No change. | **Rejected** by the finding above; `env.try` stays the gate. |

### Packages inside the sandbox

| Candidate | Fit |
|---|---|
| Squid allow-list of registries (`registries` in the profile, CONNECT to port 443 only; already used by the `coding` profile, ADR-037 question 8) | **Selected.** Already deployed and tested; per-profile hostnames. |
| A persistent per-profile [uv cache](https://docs.astral.sh/uv/concepts/cache/) mounted read-write into the unit (already used by the `try` profile, reset past a size cap) | **Selected.** Makes repeated installs fast. One workspace unit at a time writes it per concurrency slot; uv's cache is safe for concurrent use by design. |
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
   - bwrap adds `--unshare-net`; the unit keeps `PrivateNetwork` off and no longer needs an address allow-list, since the namespace has no route out;
   - the launcher bind-mounts two Unix sockets: the profile's proxy relay and the attempt's tool endpoint;
   - a small start-up wrapper inside the sandbox starts `socat` bridges: the proxy on `127.0.0.1:3128` (`HTTPS_PROXY`/`HTTP_PROXY` point at it) and the endpoint on `127.0.11.1:<port>` (so `ANTHROPIC_BASE_URL`, MCP and `cardea-change` keep their URLs);
   - on the host, a socket-activated `systemd-socket-proxyd` unit per proxied profile relays the proxy socket to squid; the tool endpoint also listens on a per-attempt Unix socket.

   The `model_api_only`, `allow_list` and `loopback` policies are unchanged; profiles without a workspace keep them.
2. **A workspace-sized profile.** The small-host kit adds `workspace`: memory 3072 MiB, 2 CPUs, 512 tasks, 2048 MiB scratch, wall time 3600 s, the `try` profile's toolchain on `PATH`, a persistent `workspace` uv cache, and `registries` for PyPI. Host owners resize it; the team kit points its workspace pools at it. A host with less memory keeps `session`, and its members test through `env.try` as before.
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
- **Operational cost.** Per workspace: two socat processes (a few MiB), the larger memory limit, and the cache on disk. On the host: one `systemd-socket-proxyd` per proxied profile, started on demand. Command records: one row per tool call, bounded per attempt.
- **Dependencies.** Debian `socat` (new in the kit's package list). `systemd-socket-proxyd` ships with systemd.
- **Retention.** Command records are kept with the run's other evidence and follow the store's retention.

## Limits

- **Not a gate.** Tests the agent runs in its workspace are its own claim. `env.try` remains the one recorded test path for review and merge.
- **Recording covers tool calls.** A `Bash` command that starts background processes is one record; what those processes do later is not recorded separately.
- **Exit codes are as the harness reports them.** Where the SDK's response does not carry an exit code, the record has only `failed`.
- **Memory.** A workspace that runs tests needs about four times the session's memory; a small host runs fewer workspace sessions at once.

## Implementation status

- **Selected:** this decision.
- **Implemented:** not yet.
- **Verified on Debian:** nothing.

## Revisit

- If the agent's in-workspace results prove reliable enough to replace `env.try` for some scenarios, record that as a separate decision with evidence; this one keeps the gate.
- If owners want blocking rules, add them as a `PreToolUse` deny with the same rule language, and record which rules may block.
- If a registry is unreachable or rate-limited from team hosts, add a caching mirror (devpi, Verdaccio) behind the same allow-list.
