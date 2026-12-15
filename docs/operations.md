# Operating the single Debian host

M5 supports the fixed Debian profile in [packaging](../packaging/README.md), using SQLite, Alembic, DBOS and systemd. Installation does not grant authority. The daemon runs as `cardea-kernel`; confined jobs use `cardea-worker` on the same machine. Use the authenticated client for tasks and the explicit host-owner commands below for maintenance. See [ADR-019](decisions/019-m5-operational-recovery.md) and the [acceptance report](../experiments/m5/M5-REPORT.md) for evidence and limits.

## Configuration and enrollment

Keep `/etc/cardea/config.json` privately owned by `cardea-kernel`, mode `0600`, inside root-owned `/etc/cardea`. Keep `data_dir` at `/var/lib/cardea`, mode `0700`. Provision SPIRE/OIDC identities separately; provider enrollment and model keys are neither package contents nor backup contents. Renew an expired host enrollment using your identity provider's procedure. The service fails closed when it cannot authenticate its runtime.

Review a private provisioning document for current supervisor, agent and runtime identities, scoped permissions and budgets. Run `cardea provision` as the kernel account. Provisioning replaces current policy; it cannot change immutable identity/task provenance or bypass the live supervisor/ancestor/platform ceiling.

## Confined worker profiles

Installed operations and agent sessions may run as confined workers under profiles that the host owner defines in `/etc/cardea-host-workers.json` (root-owned, not group- or world-writable). See [ADR-028](decisions/028-configurable-worker-profiles.md) for the format and limits. Networked profiles reach only their loopback egress proxy, which must enforce the same hostname list as the profile. Keep session credentials in root-only files under `/etc/cardea/credentials/`. After changing the file, restart `cardea-kernel`. The package installs the matching `/usr/libexec/cardea-host`; source-based acceptance hosts must rerun their helper installer, or the source-hash probe refuses to start. Debian enforcement of these profiles is not yet verified.

### Workspace sessions

A profile with `"policy": "workspace"` ([ADR-042](decisions/042-trust-at-the-workspace-boundary.md)) runs a session that can use its own loopback. Its unit has a private network namespace: tests, a preview server and `cardea-preview shot` can serve and connect there, and nothing else is reachable, neither another listener on the host nor an address on the network. The model API and the package registries in `registries` come through `network.relay`, a socket-activated `systemd-socket-proxyd` that connects to the profile's squid port; the tool endpoint of the attempt comes through a per-attempt Unix socket the kernel creates in `/var/lib/cardea-host/.endpoints` (owner-only). The helper renames it into the job's own staging directory, which only root can write, checks it there (a socket of the kernel's, owner-only, with no other name) and hands it to the worker account; the unit binds it from there, so a link or file the kernel swaps in is refused and the sandbox never opens a path the kernel controls. Inside, `socat` puts both on the unit's loopback, so the URLs a session is given are unchanged. See [deploy/small-host/README.md](../deploy/small-host/README.md), section 4, step 11.

- **Selection.** `agent_session.workspace_profile` and `workspace_worker` (or `confined.workspace` of a registry entry) name the profile for runs with a workspace. A run without one, and a host that names none, keep `session`.
- **Refusals.** The helper refuses a start when the attempt's socket is missing or not the kernel's own owner-only socket with one name (`endpoint_socket_missing`, `unsafe_endpoint_socket`; the second also if it was swapped as the helper took it, after staging, so the kernel reaps the job) or the profile's relay is not a root-made socket (`proxy_relay_missing`).
- **Caches.** The profile keeps a `uv` and `mypy` cache for each agent principal (`cache_per_agent`; `/var/lib/cardea-host/cache/workspace/<agent id>`). A cache is code the next job runs, and uv has no read-only cache, so one agent's must not reach another's sandbox, and `env.try`'s (the gate) is never one of them. Each agent's directory is capped like any profile cache and starts over past the cap, and one unused for 30 days is removed (a few at each start). The helper refuses a start without a well-formed principal (`invalid_agent`) and a principal sent to a profile that does not key its cache by one (`agent_not_allowed`).
- **The caches' disk.** An agent can fill its cache while a job runs, and a full disk under the kernel's store crash-loops the kernel. So `/var/lib/cardea-host/cache` is a filesystem of its own of fixed size (a sparse ext4 image and a mount unit; `setup.cache_size_gib`, 16 by default). The helper refuses a per-agent cache job without it (`cache_unavailable`; `allow_shared_disk_cache` in `/etc/cardea-host.json` is for a development host) and, once the filesystem is more than 90% used and the job's own cache has been reset, refuses it with `cache_full`. Free space by removing a retired agent's directory under `cache/workspace`.
- **Authority.** Unchanged. The session holds no repository credential, and what it runs in its workspace is its own claim: the merge gate still needs a passing `env.try` receipt for the head.

## Restart and reboot

Use `systemctl restart cardea-kernel` or reboot the host. DBOS recovers the **current** shared database. Durable waits remain waiting and can receive authenticated input/resume. A host intent interrupted before receipt settlement becomes `outcome_unknown`, even if its process might have finished. It is never automatically retried or called successful. Preserve `/var/lib/cardea-host`, including reconciliation tombstones; do not clear it to force a retry.

## Upgrade

The verified compatibility path is package `0.1.0-1` / schema `m4_001` to `0.1.0-2` / schema `m5_001`, keeping DBOS `3.0.0` and workflow version `cardea-m1-v1`. Later service schemas, up to the current head `m36_turn_spec`, have portable migration tests only; no package upgrade across them has run on Debian (see the [Debian acceptance checklist](acceptance/debian-adr-034-037.md)). Arbitrary future dependencies, runtime versions and host versions require another fit test.

1. Arrange a maintenance window, stop admissions and reconcile outstanding work. Stop with `systemctl stop cardea-kernel`.
2. As `cardea-kernel`, run `cardea backup /private/path/pre-upgrade.sqlite3 --config /etc/cardea/config.json`. The destination must not already exist.
3. Install the reviewed package. Package replacement stops the daemon and leaves it stopped; scripts neither migrate nor provision.
4. Run `cardea init --config /etc/cardea/config.json` as `cardea-kernel`. It checks compatibility, preserves a pre-migration snapshot and applies Alembic transactionally. Repeating `init` on the current schema changes nothing and makes no redundant backup.
5. Run `cardea verify --config /etc/cardea/config.json`, then start the service and inspect `cardea diagnostics` plus authenticated `/v0.2/system` and a permitted test task.

A failed migration rolls back. An unsupported schema/runtime refuses startup. Do not downgrade the database: an older package refuses an M5 store. Reinstall the supported package to recover from accidental binary downgrade; existing receipts remain unchanged.

## Backup and snapshot restore

A stopped-service backup uses SQLite's backup API and contains metadata, objects, journal, policies, budgets and DBOS state consistently. It is a private standalone SQLite file, independent of WAL sidecars. It contains sensitive workload and authority history: retain it privately, use your storage provider's encryption/access controls, and transfer it through an authenticated private channel.

An old snapshot cannot know about later revocations, spending or effects. Restore therefore seals historical execution rather than resuming it:

1. Stop the service and confirm the old executor is stopped. Retain the host reconciliation directory; never roll it back with a database snapshot.
2. Run `cardea restore /private/path/snapshot.sqlite3 --config /etc/cardea/config.json` as `cardea-kernel`. It rejects unsafe files, sidecar-dependent copies, unsupported versions, broken artifacts/references, clock regression and still-live copied worker leases. A lease rejection requires waiting for its real expiry.
3. Restore validates and migrates private staging before publication. It keeps the original DB/WAL/SHM in a private `before-restore-<uuid>/` forensic directory, even if corrupt. A durable `.restore-in-progress` marker blocks opening interrupted publication; rerun the restore to finish. **Do not delete the marker to force startup.** Validation failure before publication leaves the destination unchanged.
4. Completed receipts/results remain unchanged. Unfinished tasks are failed; running operations become `outcome_unknown`. All restored principals are disabled and all restored policies removed. Provision current identities and reviewed authority explicitly before starting the daemon.
5. The command, diagnostics and authenticated `/v0.2/system` expose `new_namespace_prefix`, such as `r<32 hexadecimal characters>.`. New effectful work must use that prefix and newly provisioned scoped budgets. Old namespaces are permanently sealed for execution, including namespace names absent from the snapshot. Historical reads still require current supervisor/ancestor/platform rights. Re-provisioning old rights or raising old budgets cannot reopen them.

Every subsequent restore creates another prefix. Stable request IDs can still retrieve a historical task under read authority; this does not dispatch it. Restoring after total-host loss cannot establish whether external effects occurred: use external reconciliation evidence. No snapshot rollback undoes an external effect.

### Rolling back an upgrade

A failed `cardea init` rolls its migration back and leaves the pre-upgrade store as it was. To go back after a migration has succeeded, do not downgrade the database. Instead:

1. Stop the service. The current store is kept: `cardea restore` preserves it in `before-restore-<uuid>/`.
2. Reinstall the previous reviewed package.
3. Run `cardea restore /private/path/pre-upgrade.sqlite3 --config /etc/cardea/config.json`, the snapshot taken in step 2 of [Upgrade](#upgrade). Restoring after total loss of the data directory works the same way; a test covers this end to end (back up, wipe, restore, resume, receipts unchanged).
4. Run `cardea verify`, provision current identities and reviewed authority, and use the new recovery namespace prefix. Work done after the snapshot is not in it; reconcile external effects from their own evidence.

## Diagnostics and verification

`cardea diagnostics --config /etc/cardea/config.json` may run online. Its JSON contains a fixed allowlist of dependency versions, configured-profile booleans, task-state counts, local checks and the recovery prefix. Errors use bounded codes; raw configuration, identities, paths, payloads, provider errors and journals are excluded. `ready` means the local schema/database, service lock and configured host probe passed. It is not proof of provider health, supervisor authority or successful task completion; check those through authenticated operations and receipts.

`cardea verify --config /etc/cardea/config.json` requires the service to be stopped. It checks supported schema/runtime, SQLite integrity/foreign keys, task and receipt snapshots/indexes, all object digests and installed-profile artifact references. Verification detects inconsistency; it does not authenticate a backup against a malicious host administrator. Host-root compromise remains outside the trust boundary.

### Liveness and readiness

Two endpoints of the running kernel follow the Kubernetes API server's `/livez` and `/readyz` convention (the IETF health-check response draft was considered; it is an expired individual draft, so the body is Cardea's own small shape):

- `GET /v0.2/livez` needs no credential and reads no state. It answers `{"status": "ok"}` whenever the process serves requests, even while the store is locked.
- `GET /v0.2/readyz` answers `{"ready", "checks": [{"name", "ok", "detail"}], "as_of"}` with HTTP 200 when every check passes and 503 otherwise. The checks run concurrently, each bounded to 8 s; a slow one fails as `timed out`, so the request never hangs. They are: `database` (a write transaction opens and rolls back; nothing is committed), `workflow_engine` (DBOS was launched by this process and its system database answers), `host_helper` (with a confined host, the helper answers `profiles`, called afresh rather than from the kernel's one-minute cache), `repository:<alias>` (each registry repository's `source` mirror is readable and its newest of `FETCH_HEAD`, `packed-refs` and loose refs is at most `mirror_max_age_seconds` old, default 900), `supervision` (no task is `running` on a lease that expired more than `lease_grace_seconds` ago, default 600: a member the kernel no longer drives) and `group:<namespace>/<name>` (the group's supervisor is enabled; a disabled one is reported as `paused`, accepted with `allow_paused=true`).
- Authorization follows `/v0.2/system`: any enabled, provisioned principal may ask, because the host-level checks reveal no more than that endpoint does. Group names, task IDs and agent IDs appear only for namespaces where the caller holds `tasks.inspect` (and the platform allows it); other namespaces still count towards `ready`, under one anonymous `groups:other` check and a count in `supervision`. A paused team's own supervisor is disabled and is refused (`principal_disabled`) like every other request it makes; the host-side check reports that as the team being paused.

`deploy/small-host/cardea/cardea-ready.py` adds what the kernel cannot see on a team host (the egress proxy and the repository-host tokens); see the [small-host guide](../deploy/small-host/README.md#unattended-updates).

Use local journald for operational investigation. Raw logs are not a redacted support bundle. The host owner controls journald limits using its standard configuration; Cardea does not change global host log retention.

### Agent-run attempt logs

The daemon writes one JSON object per line to stderr, which journald stores under `cardea-kernel`. `log_level` in the service configuration sets the level (default `INFO`); the `CARDEA_LOG_LEVEL` environment variable overrides it. Every agent-run attempt logs, with its `task_id` and `attempt`:

- `attempt started` (harness, model, lease expiry, attempt timeout) and `attempt finished` (outcome, failure code, duration, turns and tool-call counts);
- `harness process started` / `harness process exited` (pid, argument vector, return code, signal, duration) for process harnesses, and `confined session starting` with the worker's `unit` for confined ones;
- `model request` / `model turn` / `model result` as the harness reports them (token counts, stop reason, provider error status, tool names), and `sdk system message: init` with the MCP server status;
- `tool call started` / `tool call finished` (operation, `operation_id`, duration, outcome code and reason), plus refused (`tool call refused`, with its code, for example `tool_busy`) and deduplicated calls;
- `harness stderr: ...`: the harness's stderr line by line;
- `attempt still running`, every `attempt_logging.heartbeat_seconds`, with `since_model_s`, `since_tool_s`, `since_output_s` (absent means never in this attempt) and `tools_in_flight`. A stall shows here first. A growing `since_model_s` with no tool in flight means the harness is waiting on the model API. A tool in flight with a growing `since_tool_s` means a tool is hung. No heartbeat at all means the kernel itself is stuck.
- lease expiry, worker reaping and recovery of an interrupted attempt, at `WARNING`.

Logs never contain tool arguments or outputs, prompts, completions, credential files, provider keys or the per-attempt endpoint token. Harness stderr is the one free-text source. It is truncated to `output_line_bytes` per line and `output_max_bytes` per attempt (later lines are counted, not logged), and scrubbed of registered secrets, bearer tokens and key-like assignments. A confined session's harness runs inside its worker, whose stderr shares the result file, so its turns and stderr are not visible in the kernel log yet. Use its tool calls and the worker unit name.

```sh
journalctl -u cardea-kernel -o cat --since -2h | jq -c 'select(.task_id == "task-...")'
journalctl -u cardea-kernel -o cat -f | jq -c 'select(.msg == "attempt still running")'
```

With `attempt_logging.files` set, each attempt's records are also written, with timestamps, to `<data_dir>/attempt-logs/<task_id>-<attempt>.log` (directory `0700`, files `0600`). Only the newest `files_retained` files are kept. The files receive the same records at the same level as the service log.

```json
"log_level": "INFO",
"attempt_logging": {"heartbeat_seconds": 60, "output_line_bytes": 2048, "output_max_bytes": 262144, "files": false, "files_retained": 200}
```

### Agent-run tool calls

The harness's MCP client must wait for tool calls that queue for a confined-worker slot. If it gives up sooner, the model is told the call timed out while Cardea still runs it. `agent_tools` in the service configuration controls this (ADR-027, revised 2026-10-26):

- `tool_timeout_seconds` (1–86400, default unset): how long the harness waits for one tool call. Unset, each attempt derives it from the slowest exposed operation's timeout plus its profile's `queue_timeout_seconds`, plus 10 s, never longer than the attempt. It reaches Claude Code as the MCP server's `timeout` and `MCP_TOOL_TIMEOUT` (milliseconds), and OpenCode as the remote MCP server's `timeout`.
- `max_concurrent_tool_calls` (1–64, default 4): tool calls of one attempt that may be in flight at once. Another call is refused before admission with the retryable `tool_busy` error and leaves no receipt. The system prompt states this limit. Size it to the host: a heavy profile with `concurrency` 2 gains nothing from many more queued calls.

A call still waiting for a slot when its client disconnects or cancels it is withdrawn, settling with code `call_abandoned`. A call already running finishes and settles. `harness session starting` logs `tool_timeout_s` and `max_concurrent_tool_calls`; `tool call refused` with `code=tool_busy` and the `tool_calls_refused` count in `attempt still running` and `attempt finished` show refusals.

```json
"agent_tools": {"tool_timeout_seconds": null, "max_concurrent_tool_calls": 4}
```

## Event triggers

An event trigger starts its agent-run template once per signed inbound CloudEvent ([ADR-035](decisions/035-event-triggers.md); worked example in [getting started](getting-started.md#3b-an-agent-run-started-by-a-signed-event)). Install it through `cardea provision`, never over the API.

- **Secret.** Create its secret file as the kernel account, mode `0600`, holding one `whsec_<base64>` per line: `printf 'whsec_%s\n' "$(head -c 32 /dev/urandom | base64)" > /etc/cardea/event-secrets/<trigger>`. Give the same value to the sender. To rotate, add the new line, switch the sender, then remove the old line. The file is reread at every delivery, so no restart is needed. Provisioning fails with `event_secret_unavailable` if the file is missing, not private or malformed. If the file breaks later, deliveries get `401 invalid_signature`, the same answer as for an unknown trigger, so senders cannot probe which triggers exist. The log line `event refused` carries the real code.
- **Exposure.** Remote senders post to `https://<listener>/v0.2/events/<trigger>` on the TLS listener. With `client_ca_file` set, a sender must present a client certificate, which most webhook senders cannot. Terminate their TLS at a proxy in front of the listener instead. The endpoint takes no bearer credential: the signature authenticates the sender, and the trigger's supervisor's live ceiling bounds what the task may do.
- **Limits.** `event_triggers.max_event_bytes` (1024–262144, default 8192) caps the whole signed body. `timestamp_tolerance_seconds` (1–300, default 300) bounds clock skew and replay. The listener's `max_request_bytes` and `max_task_request_bytes` still apply. The resulting request, template plus event, must fit `max_task_request_bytes`.
- **Inspection.** `GET /v0.2/triggers` shows recent `deliveries`. A `refused` delivery carries the admission code and leaves the event open for the sender's retry. The log line `event admission refused` carries the same code.

```json
"event_triggers": {"max_event_bytes": 8192, "timestamp_tolerance_seconds": 300}
```

## Collections and records

Collections are shared, versioned records with a JSON Schema ([ADR-034](decisions/034-agent-groups-and-shared-records.md), slice 1; worked example in [getting started](getting-started.md#8-a-shared-collection-of-records)). Migration `m10_records` adds the `collections`, `records` and `record_events` tables.

- **Who manages them.** A supervisor applies its own collections with `PUT /v0.2/collections/{name}`. It needs the right `groups.manage` in the namespace, with a matching `platform` row, as for every right. The host owner grants that right by provisioning; there is no host-owner collection file.
- **Grants.** The built-in operations `records.create`, `records.get`, `records.query` and `records.update` are always installed. They are authorized by resource-qualified grants `record:<collection>/<action>` (`create`, `read`, `update`), provisioned like any other right (`"operation": "record:work/update"`, with `delegate` for supervisors). Revoking one stops the next call of every task that relies on it.
- **Limits.** Record data is at most `max_record_bytes` (64–49152, default 16384) of canonical JSON, with at most 16 labels and 32 links. A query page holds at most 100 records and 56 KiB. Guards are CEL with ADR-036's limits: 512 characters, no comprehension macros, a fixed function list, failing closed.
- **Recovery.** A create or update interrupted by a crash becomes `outcome_unknown`. The 30 s reconciliation loop settles it from `record_events`, which records the receipt of every change: the change happened exactly when its history row exists.
- **Claims.** A collection's `claims` (`lease_seconds` 300–2592000, default 14400; `max_per_holder`; `max_followups`; `standalone`; `fence_writes`, default true, which lets only the holder with its current epoch write a held record) enable `records.claim`, `records.release` and `records.claimed` under the grant `record:<name>/claim` (and `read` for `records.claimed`). The trigger tick releases lapsed claims and admits follow-up runs for idle group members; each release appends a `claim_expired` history row and a journal event `record.claim_expired` whose `reason` is `lease_expired` or `followups_exhausted`. A claim that lapses after its follow-ups also sends the collection's supervisor a message from the kernel runtime. Applying a group, or a collection a group uses, is refused with `claim_lease_too_short` when the lease is below 2 x attempts x attempt timeout + 240 s for a pool granted `claim`.
- **State machines.** A collection's `states`, `initial`, `terminal` and `transitions` drive `records.transition`, authorized by `record:<name>/<transition>`. Migration `m13_state_machines` adds the columns it needs. Removing a state that records occupy is refused with `409 state_occupied` unless the spec maps it with `migrate`; the PUT moves those records and records `migrated` history (preview it with `?dry_run=true`). A transition with `approval` waits for a principal holding the `approve` mode on `record:<name>/<transition>` (with a matching `platform` row); `approve` on `records.transition` itself does not decide it. Transitions, claims, expiry and migrations append `cardea.record.*` journal events.
- **Turns ([ADR-046](decisions/046-org-chart-out-of-the-kernel.md)).** A collection's optional `turn` block says whose turn it is on a record (`waiting_on` and `waiting_since` in its data), and the kernel holds no role, collection or operation of its own. `values` are the allowed holders; `live_states` are the states in which events move the turn and `board_states` those in which boards show it (a terminal state clears it). `hold_argument` names the transition argument that sets the turn directly. `chain` is an ordered approval chain: a settled operation that names a `record_id` and is listed in `start`, `approve` (with exact `match` values on its arguments, RFC 6901) or `request_changes` moves the turn of that record, in the settling transaction. The approver is the last segment of the caller's pool name when it is one of `values`; the item's `required_field` lists who must approve (asked in the order of `values`), else `default_required`. `reminders` maps a value to a pool and wakes its first active member every `every_seconds` the record has waited, at most `max` times. A bad block (an unknown state, a value outside `values`, a terminal live state, a field a closed schema lacks, a pool name that is not an identifier) is refused when the collection is applied; a collection without the block gets none of this, and its stored digest is unchanged. Migration `m36_turn_spec` gives an existing collection named `work` with the states `in_progress` and `in_review` the block the team kit renders, so an upgraded store keeps its behaviour without a re-apply.
- **Draining and deletion.** Lowering a pool's `replicas`, removing or renaming a pool, or `DELETE /v0.2/groups/{name}` drains members on the minute tick (migration `m14_group_drain`): no new slots, claims or pool mail; the current run may finish until the pool's `drain_timeout_seconds` and is then cancelled; then claims are released, mail is re-addressed to the pool (or dead-lettered with notices), triggers are removed and the principal is disabled. `status.observedGeneration` (and `status.state` for a deleted group) shows when it converged. `DELETE /v0.2/collections/{name}` is refused while a group lists the collection and otherwise leaves a tombstone that keeps records and history; the name cannot be reused.
- **History.** `record_events` is append-only (SQLite triggers refuse `UPDATE` and `DELETE`), and records are never deleted. `GET /v0.2/collections/{name}/records/{record_id}/events` pages it for the supervisor and for holders of `record:<name>/read`.

## Claims on artifacts

Built-in operations `claims.acquire`, `claims.release`, `claims.list` and `claims.force_release` keep one exclusive claim per path, branch, pull request or free name, so two agents do not build the same thing ([ADR-044](decisions/044-artifact-claims.md); migration `m34_artifact_claims`).

- **Grants.** `claims:read` (`claims.list`), `claims:acquire` (`claims.acquire` and `claims.release`) and `claims:force_release`, provisioned like any right and checked under the live ceiling at every call. A path, branch or change also needs `repo:<alias>`; a name needs none. `claims:force_release` is a third action beside the ADR's two: a member's `claims:acquire` must not carry the supervisor's act. The team kit grants workspace roles `claims:read` and `claims:acquire` only.
- **Claims.** The holder is the calling principal, never an argument. A key conflicts with another holder's live claim of the same repository and kind when the keys are equal or, for paths, one is a subtree (`apps/web/`) holding the other, by path segments. A repository's claims are host-wide (its alias comes from the host's one registry), so two namespaces conflict on one repository; a name belongs to its holder's namespace. Of several concurrent conflicting claims exactly one wins; the rest get `artifact_claimed`, naming the holder, the key and when its lease ends. A principal's own overlapping claims never conflict. The lease is 4 hours by default (`lease_seconds` 300 to 604800); each acquisition of a key increments its epoch, which continues across releases. One principal holds at most 16 live claims (`claim_limit`).
- **Keys.** Paths are POSIX, relative, NFC, at most 512 bytes, with no `.`, `..` or empty segment, no control character and no leading `/`; a key that breaks a rule is refused with `claim_key_invalid`, never corrected. A name may also hold `/` (`api:/v1/tasks`).
- **Renewal and expiry.** Re-acquiring a held key renews it, and an attempt start of the holder's run extends its live claims to at least the attempt's deadline plus 120 s. Nothing else renews (the record claims' progress rule is not used). The minute tick releases lapsed claims (at most 256 a tick), and a group member that is removed releases its claims (`member_removed`); a draining member takes no new ones.
- **Gates.** `vcs.open_change`, `vcs.comment`, `vcs.review`, `vcs.merge`, `vcs.close_change`, `vcs.hand_over` and `vcs.push_branch` refuse a branch or pull request another principal holds before they run. `vcs.push_branch` also reads the paths its change touches from the bundle, with git (what each new commit changes, and the net change against the host's default branch, which it reads from the host), and refuses one another principal holds; with the registry's `claims: required` every path must be inside one of the caller's own claims. The claims are those live when the call was dispatched; a push dispatched without them is refused (`claims_unavailable`).
- **Supervisor.** `claims.force_release` needs `claims:force_release` and a task whose supervisor holds `groups.manage` in the namespace (`namespace_supervisor` otherwise), and takes back only claims held in that namespace. The holder is fenced: it presents an epoch behind the key's next acquisition and gets `claim_lost`.
- **Journal.** `cardea.artifact.claimed`, `cardea.artifact.released` and `cardea.artifact.claim_expired`, subject `<repository>/<kind>/<key>` (a name: `<namespace>/name/<key>`), with the holder, epoch and reason; event triggers may match them.
- **Recovery.** Claims are rows of `artifact_claims` and survive a restart. An interrupted `claims.acquire`, `claims.release` or `claims.force_release` is settled from the receipt the row records; a renewal leaves no mark and is reported as not applied, so the caller calls it again.

## Objectives and the verifier

An objective is a kernel object with acceptance criteria and an independent verifier ([ADR-045](decisions/045-objectives-and-verifier.md)). Migration `m35_objectives` adds the `objectives` and `objective_rounds` tables.

- **Who sets them.** The owner (a supervisor) creates an objective with `POST /v0.2/objectives` and withdraws it with `POST /v0.2/objectives/{id}/cancel`. It needs the right `objectives.manage` in the namespace, with a matching `platform` row. The request names the lead (an `instance`, which must be a member of one of the owner's groups, or a `pool` of one) and the verifier pool `<group>.<pool>`, which must belong to a live group of the same owner, hold the grant `objectives:verdict` and not contain the lead. A `client_key` makes a repeat return the objective already created. `GET /v0.2/objectives/{id}` shows the criteria, the rounds and the verdicts to the owner, the lead and the verifier pool; anyone else gets 404.
- **Criteria.** At most 16 per objective, at least one observed. `receipt` criteria count distinct successful receipts of an installed operation in the namespace since the objective was created, whose arguments and output match exact values (RFC 6901 pointers); `record` criteria check a record's state; `judged` criteria are prose for the verifier. The definition is at most 20 KiB, a submission 6 KiB and a verdict 12 KiB, measured as the kernel measures a receipt (canonical JSON, which escapes non-ASCII text: an emoji counts 12 bytes). A `receipt` criterion reads the successful receipts of its operation through the index `operations_succeeded_by_name`, newest first, until it has the count it needs or the receipts since the objective was created run out, so a met criterion is never missed. Values are compared as JSON types: `true` is not `1`.
- **Grants.** Agents use the built-in operations `objectives.get`, `objectives.list`, `objectives.create`, `objectives.submit` and `objectives.verdict` under the grants `objectives:read`, `objectives:create`, `objectives:submit` and `objectives:verdict`, provisioned like any other right. Only the lead (the agent, or a member of the lead pool) submits and creates child objectives; only a member of the verifier pool that is not the round's submitter decides, and a run that a submission event started decides only that objective and round. `objectives.get` and `objectives.list` answer only to the parties (the lead, the verifier pool, the lead of an ancestor objective); anyone else gets `objective_not_found`. Output is bounded by size: `list` pages, and long text in `get` is clipped with `truncated: true`.
- **Rounds.** `max_rounds` is 1 to 6 (default 3) and `deadline_seconds` 60 s to 30 days (default 24 h). A submission whose observed criteria fail is a failed round with source `kernel`; one that passes them, with judged criteria, is `verifying` and appends `cardea.objective.submitted`, with the submitter as `actor` and the verifier pool as the `verifier` attribute, so a pool's journal trigger can filter on it. Every closed round appends `cardea.objective.verdict` and mails the submitter from the kernel. The minute tick fails a round with no verdict by its deadline with `verifier_timeout`. Cancelling an objective closes its open round with a verdict event (outcome `cancelled`) and mail to the submitter.
- **Limits.** An objective has at most 32 children and nests at most 3 levels below its root.
- **Recovery.** Objectives and rounds are rows in the kernel store. A submission, verdict or child interrupted by a crash is settled by the reconciler from the receipt on its row.

## Group spend and windowed expectations

A group and each of its pools may set `spend: {usd, window: day|week, timezone}` ([ADR-034](decisions/034-agent-groups-and-shared-records.md), slice 9). Migration `m15_spend` adds `run_attempt_costs`, `spend_reservations` and `expect_window_reports`.

- **Admission.** A member run reserves its `max_cost_usd` against the current window of both accounts, and is refused with `429 budget_exhausted` when either would exceed its ceiling. A refused trigger slot or journal event is recorded as refused.
- **Settlement.** When the run has ended, its reservation settles to the cost its attempts reported, and the unused part is released. A run with an attempt of unknown cost (a lost attempt, or a harness that does not meter) keeps its full reservation (state `unknown`). A retry or an approval continuation does not start once the run's group or pool account is at or over its ceiling for the window it was charged to; the run then fails with `budget_exhausted` and the kernel mails the supervisor. Spend is metered, not a provider bill.
- **Inspection.** `GET /v0.2/tasks/<id>/run` shows `spend`: each attempt's reported cost, the total and the reservation. Every agent run records its attempts' cost, in a group or not.
- **Windowed expectations.** A pool's `expect_window` entries (`operation`, optional `transition` for `records.transition` and `match` on arguments, `min`/`max`, `window`, `timezone`; or `any_of` such counts, met when one is) are checked by the minute tick (step `cardea.m8.groups.windows`) once each window has closed. A miss sends `expectation_unmet` or `expectation_exceeded` mail from the kernel runtime to the supervisor; nothing fails a run after the fact. Only the latest closed window is checked, so longer downtime skips earlier windows, and windows that began before the group existed are not checked.

## Approval waits

Single-operation tasks and agent runs can wait for an approver before an effect runs ([ADR-036](decisions/036-approval-waits.md); worked example in [getting started](getting-started.md#4b-an-effect-that-waits-for-approval)).

- **Configuration.** Default rules live in the operation descriptor (`cardea.approval`). Host rules go in the provisioning document under `approvals.entries`, one per namespace and operation, and replace the descriptor default there (an empty `rules` list makes the operation autonomous in that namespace). `cardea provision` replaces them as a whole, like policy; the `policy.updated` event and `service_meta.approval_rules_digest` carry the rule-set digest. Provisioning refuses rules for operations that are not installed and conditions that do not pass the ADR-036 static checks.
- **Approvers.** A permission row with `"approve": true` installs the Casbin `approve` mode; `"allow": false` makes it approve-only. A `platform` row with `"approve": true` for the same namespace and operation is required too. The requesting agent, the kernel runtime and the agent and runtime of any ancestor task can never approve; the supervisor can, unless a rule sets `distinct_from_supervisor` (`403 four_eyes_required`).
- **Inspection.** `GET /v0.2/approvals?namespace=<ns>&state=pending` lists requests the caller may decide or supervises; `GET /v0.2/approvals/<id>` shows the whole frozen intent; the task view shows `waiting_for`. The journal carries `approval.requested`, `approval.decided`, `approval.expired`, `approval.withdrawn` and `approval.void` in the task's namespace, plus the per-request `approval.<id>`, without arguments; route them to people with an event trigger or a client of the events API.
- **Restart.** A waiting task holds no lease and no workflow; the request, the task and its checkpoint are in SQLite, so restarts change nothing. A decision enqueues the continuation workflow `cardea:<task>.approval.<request>` in its own transaction.
- **Expiry.** A request expires at `expires_at`: the rule's `expires_after_seconds`, capped by the task deadline, or the deadline when no rule sets it. The existing minute schedule (`cardea-triggers`, step `cardea.m6.approvals.expire`) expires overdue pending requests, so an expiry is applied at most about a minute late; a request that passed `expires_at` while the daemon was down expires on the first tick after it starts. A single-operation task then fails with `approval_expired` whatever `on_expiry` says; an agent run resumes and is told (`on_expiry: resume`, its default) or fails (`fail`). A decision after `expires_at` is refused with `409 approval_expired`, before or after the tick. If the request could no longer run at expiry (descriptor version or live ceiling changed), it becomes `void` and the task fails with `approval_void`. An expiry that fails is logged (`approval expiry failed`) and retried on the next tick.
- **Cancel.** `tasks.cancel` on a waiting task marks its pending request `withdrawn` in the same transaction; a later decision gets `409 approval_closed` with `"state": "withdrawn"`. Cancelling a task whose approved request has not started voids the request (`task_cancelled`).
- **Agent runs.** A held tool call returns `{"status": "approval_pending", "request_id", "expires_at"}` at once (as an MCP error result, so output schemas do not apply), creates no receipt and uses no tool-call budget. A run has at most one open request: the same call while it is pending returns it again, a different held call is refused with `approval_pending`, and more than `max_approval_waits` requests (default 4, at most 16) with `approval_limit`. When the attempt ends with a request open, or with one that closed during the attempt, the run waits (`waiting`, log line `run parked for approval`) instead of finishing; expectations are evaluated only once no request is open. A closed request enqueues the continuation workflow `cardea.m6.agent_run.approval` on the agent-run queue; that attempt runs an approved call as `apr-NN` first, then the session gets one `<approval>` block per closed request (decision, approver, time, reason, and the result of `apr-NN`). A continuation attempt does not use a retry; an attempt that parks after a successful session uses none either, a failed one still does. If an attempt loses its lease after proposing, the next attempt parks again without a session. Parking settles the attempt's leased mail: consumed if the session succeeded, released for redelivery if it failed. `approval_wait_seconds` (at most 30 days) is added to the run's deadline at admission; `expires_at` never exceeds the deadline. Cancelling a waiting run cancels it at once and withdraws its request.
- **Agent approvers.** An agent run may decide requests through the built-in tool `approvals.decide` (list it in `operations`). Each call is checked live: the run's agent needs the `approve` row on the operation, the run must be granted `approve:<operation>`, and its supervisor (and every ancestor's) must hold `approve` and `delegate` on it, as the platform allows; the requester exclusion applies. Admission checks the same `approve:<operation>` grant against the supervisor.
- **Not yet.** Per-grant rules in agent-run requests and triggers (ADR-036 slice 5). A snapshot restore voids open requests (`snapshot_restored`).

## Mailboxes, context and journal triggers

These are the rest of [ADR-034](decisions/034-agent-groups-and-shared-records.md) (slices 5–7; worked example in [getting started](getting-started.md#9-a-pool-that-wakes-on-mail-reads-its-context-and-stays-within-budget)). Migrations `m11_mailboxes` and `m12_journal_triggers` add their tables.

- **Mail.** Addresses are an instance, a pool `<group>.<pool>` or a group. A sender needs `mail:<address>`, and the platform must allow it there. A message is leased to a run when its attempt checkpoints. It is consumed when the run succeeds and released when it fails or is cancelled. After `max_deliveries` (1–10, default 3) it is dead-lettered, and the sender and the supervisor get a notice. The kernel's own notices (dead letters, spend, windowed expectations, content refusals) come from the kernel runtime.
- **Context.** A run's context blocks are read in one snapshot. Each block is cut to its `max_bytes`, and all of them together to `context_max_bytes` (default 24 KiB, at most 64 KiB). The inbox (default 6 KiB) and the caller's claims are never dropped entirely.
- **Journal triggers.** A pool's `event` triggers read the group's own kernel journal (`cardea://<namespace>`): `cardea.mailbox.*`, `cardea.record.*`, `cardea.artifact.*` and `cardea.approval.*` events. The minute schedule (`cardea-triggers`, step `cardea.m6.journal_triggers.tick`) admits each matching event once, through the same admission and live ceiling as any trigger. A member is not woken by its own actions unless `include_own` is set. While its run is unfinished, further events coalesce into one follow-up admission.
- **Overview.** `GET /v0.2/groups/{name}/overview?namespace=` gives the supervisor one read snapshot of the group: pools and members, collections, mail, open approvals, spend and recent journal events.
- **Needs you.** `GET /v0.2/groups/{name}/needs-owner?namespace=` lists, from the group's collections whose `turn` block has an `owner` ([ADR-046](decisions/046-org-chart-out-of-the-kernel.md)), the records whose `waiting_on` is the block's `owner.value` and whose state is not terminal, longest wait first across the collections. Each says what is needed: `Approve <label> v<N>: <title>` (`kind` is the label) when the item has a positive integer in the approval's `version_field`, or its title matches the approval's `title_pattern`; otherwise `Answer a question: <title>` (`kind` is `question`). `mock_version` and `mock_url` are the response's field names for the version and the link (the approval's `url_field`, an https or same-site URL), whatever the label. `POST /v0.2/groups/{name}/needs-owner/{record_id}/decision` with `{"decision": "approve" | "request_changes" | "answer", "comment"}` records the owner's decision in the block's `decisions_collection`, which must be one of the group's collections (otherwise `collection_not_found`), titled `<Label> approved: <record_id> v<N>`, `<Label> changes requested: <record_id> v<N>` or `Owner answer: <record_id>` (`<Label>` is the label with its first letter upper-cased), in the item's transaction, and gives the item's turn to `owner.hand_to`. The team kit's block (label `mock`, decisions in `decisions`, hand-off to `tl`) gives the titles `Mock approved: ...` and `Mock changes requested: ...`. A collection without `turn.owner` is never listed or decided (`record_not_found`). Only the group's supervisor may read or decide; a comment is required except to approve; an item that no longer waits on the owner is refused (`not_waiting_on_owner`), so a repeat records nothing twice. The dashboard's `/needs` page renders this view; its server adds names, clean text, a digest of the members' updates and the teams' repeated failures to the response it serves (`deploy/team-kit/dashboard_derive.py`), and changes none of the fields above. The owner notice of the optional email component (`owner_notice` in its configuration) reads the same blocks: for a record in a collection with `turn.owner`, in the block's `live_states`, whose `waiting_on` is `owner.value`, it mails the owner when the wait starts and once more a day later.
- **Owner's board.** While the namespace has a board (`board_settings`), the group's supervisor can use it as the owner: `GET /v0.2/groups/{name}/board` (channels with the posts new to the owner), `GET .../board/posts?channel=&before=`, `GET .../board/posts/{post_id}` (thread), `GET .../board/search?query=`, and `POST .../board/posts`, `.../posts/{post_id}/replies`, `.../posts/{post_id}/pin` and `.../board/read` (mark all read; the owner's marker `board_owner_marker` is separate from the members'). An owner's post has the author `owner`, set by the kernel, goes through the same channel, size, daily-limit and content-gate checks as an agent's, and returns a receipt id (`owner-...`); a repeated `client_key` stores one post. Without a board every call answers `board_disabled` (404); no other identity can write. The dashboard's `/board` page and its nav entry exist only while some team has a board.

## Long confined operations and `code.session`

[ADR-023's amendment](decisions/023-installed-operation-registry.md#amendment-2026-11-16-long-confined-operations) lets a confined operation run up to its profile's `wall_seconds`, at most two hours. A call longer than five minutes holds a five-minute lease that a heartbeat renews every minute. If a renewal is refused, the worker stops and the call becomes `outcome_unknown`. A descriptor whose timeout exceeds the installed profile's wall time is refused with `409 operation_timeout_exceeds_profile`. Artifacts (`max_artifact_bytes`, at most 11 MiB) are stored as task-owned objects of at most 1 MiB each.

`code.session` ([ADR-037](decisions/037-coding-and-vcs-operations.md) slice 3, package `packages/cardea-coding-ops`) is the first such operation. The host owner names a read-only JSON file in `CARDEA_CODING_CONFIG` holding the harness; repositories come from the repository registry below. A call needs `repo:<alias>` for its repository, exactly as `vcs.*` does, and without it is refused before any worker starts. The harness: `"kind": "claude-code"` runs the pinned Claude Code CLI headless with repository settings, hooks and MCP servers turned off. The operation needs the confined profile `coding`; on a host without the ADR-028 helper it is refused. The small-host kit has the profile and an example configuration (`deploy/small-host/cardea/cardea-host-workers.json` and `cardea-coding.json`). The profile reaches the model API and, for the gates' dependencies, the package registries in its network's `registries` list: exact hostnames, over TLS on port 443 only, through the same egress proxy (ADR-037 question 8). The kit lists PyPI (`pypi.org`, `files.pythonhosted.org`); add other registries, such as `registry.npmjs.org`, to the profile and to the proxy together. Network isolation comes from the profile, not from the coding file. The proxy allows a profile's registries per port, so every process in the unit can reach them: the coding agent, which runs with the proxy variables, and any code in the checkout, which can name the proxy address itself. `"dependencies": "registries"` in the coding file also gives the gates the proxy variables. `"dependencies": "cache"` gives the gates only a read-only, pre-provisioned cache. It is the strict option only together with a profile and proxy that list no registry, which the kit ships as a set in `deploy/small-host/cardea/strict-cache/`. The helper tells the worker which registries its profile allows (`CARDEA_REGISTRIES`). A setting that disagrees fails each call with `dependencies_mismatch` before anything runs: `cache` on a profile with registries, or `registries` on one without. The harness and the gates run agent-written code as the worker's own uid, so the worker contains them (`cardea.hosts.isolation`):
- before anything runs, it makes itself non-dumpable and a child subreaper, so same-uid code cannot open `/proc/<worker>/fd/N` or read its memory, and a detached `setsid` descendant stays findable;
- each harness run and each gate runs in its own session; when it ends, or on its timeout, every process it left is killed through a pidfd, and a survivor fails the call with `isolation_failed`;
- the change is fixed before the gates run: if a gate alters the commit, the refs, the tracked files or the repository configuration, the call fails with `gate_changed_checkout`.

Same-uid code can still signal the worker: the profiles' seccomp filter blocks `ptrace` and `pidfd_getfd` (`@debug`), not `kill`. A killed worker reports nothing, and the call is recorded as a worker failure, never as a result. Commands run with an environment built from nothing. Only the harness receives the profile's model credential, and a change or output that contains it is refused with `credential_in_change`. The harness is tested against a fake `claude` only. The Debian fit test in [`experiments/code-session`](../experiments/code-session/README.md) is written but has not run. The repository-host operations are below.

## Repository registry

One host-owner file, named by `CARDEA_REPOSITORIES`, lists the repository aliases that both `code.session` and `vcs.*` read ([ADR-037](decisions/037-coding-and-vcs-operations.md)). Set the variable for the kernel and for the `code-session` worker. The small-host kit uses `/opt/cardea-code/repositories.json` and the drop-in `cardea-kernel.service.d/repositories.conf`. The file must be a regular file of at most 256 KiB that neither group nor others can write, or it is refused with `unsafe_repositories`. Each alias holds:

- `source`: the read-only mirror `code.session` clones.
- `owner`, `name`, `api_url`, `git_url`: where `vcs.*` pushes and opens changes. Give all four or none. An alias without them is read-only, and `vcs.*` treats it as unknown.
- `gates`: the commands `code.session` runs on the change.
- `branch_prefix` (default `agent/{group}/`): pushed branches must start with it.
- `require_up_to_date` (default `false`): `vcs.merge` refuses a pull request whose head does not contain the base branch's current head (`merge_behind_base`). Only for an alias `vcs.*` acts on. Turn it on wherever the host's own rules do not require up-to-date branches, in particular with `host_rules: waived`.

- `claims` (default `optional`): with `required`, `vcs.push_branch` refuses a change that touches a path outside the caller's own live path claims (`artifact_unclaimed`, [ADR-044](decisions/044-artifact-claims.md)). Only for an alias `vcs.*` acts on. The kernel reads it when it dispatches the push; a registry that cannot be read fails the call, and a host without a registry (the deprecated package files) cannot require claims.

Callers need `repo:<alias>` to name an alias in either package.

**Deprecated.** For one release the old locations still work, with a deprecation warning (`repositories_deprecated` in the log): `repositories` in `CARDEA_CODING_CONFIG`, and `repositories` and `branch_prefix` in `CARDEA_VCS_CONFIG`. If the registry is also set and disagrees with them on any alias, the kernel refuses to start with `repositories_disagree`, and each call is refused the same way. To migrate, move the entries into the registry, check that the kernel starts, then delete them from the package files.

## Repository-host operations

The `cardea-vcs-ops` package installs `vcs.push_branch`, `vcs.open_change`, `vcs.comment`, `vcs.review`, `vcs.merge`, `vcs.read_change`, `vcs.pr_view`, `vcs.pr_checks`, `vcs.pr_diff` and `vcs.pr_reviews` (read-only views of one pull request; each result names the `head_sha` and `base_sha` it describes, and `expect_head` returns `head_changed` instead of a stale body), `vcs.list_changes` (open pull requests with head, review state and check state; read-only, needs `repo:<alias>`) and `vcs.check_repository` ([ADR-037](decisions/037-coding-and-vcs-operations.md), slices 4 and 5, without credential minting).

- **Confined.** The installed descriptors run in the `vcs` worker profile (ADR-028), one worker per operation, so they need host execution and the root helper. See [deploy/small-host/README.md](../deploy/small-host/README.md), section 4, step 9. The service process holds no repository credential; the worker reads the repository registry (`CARDEA_REPOSITORIES`) bound read-only.
- **Configuration.** A JSON file named by `CARDEA_VCS_CONFIG` (in the worker, `/opt/cardea-vcs/vcs.json`) holds `allow_approve` (default false) and the credential provider. With `personal_access_token` or `profile_credential` it holds no secret and may be a root-owned, read-only file; with the test provider's token it must be private. Repository aliases, their hosts and branch prefixes come from the repository registry. Install the descriptors from the package's `descriptors/` directory under `operations_dir`.
- **Authority.** Each call needs the operation's grant and `repo:<alias>` in the caller's live ceiling. Provision supervisor rows for `repo:<alias>` like any right, with `delegate` to pass it to group pools.
- **Branches.** Only group members push or open changes, under `agent/<group>/`; other names are refused with `branch_not_allowed` before any network call. `APPROVE` reviews are refused with `approve_refused` by default. `allow_approve: true` allows them for every caller, and `allow_approve: ["<group>.<pool>", ...]` allows them only for members of those pools.
- **Merging** ([ADR-037 amendment 2026-11-17](decisions/037-coding-and-vcs-operations.md#amendment-2026-11-17-the-developer-merges)). `vcs.merge` squash-merges a pull request for the member that opened it. It needs `"merge": {"reviewer_login": "<account>"}` in the configuration, the `vcs.merge` grant and `repo:<alias>`. It is refused, with nothing sent, unless all of these hold:
  - the kernel's first `vcs.open_change` receipt for the pull request names the caller; or, newer than that, the team lead's newest `vcs.hand_over` of it does; or, when the call passes `record_id` and the pull request is that record's change (opened for it, or from a branch that names it), the record's newest `start` receipt names the caller (the newer of hand-over and start wins);
  - an allowed pool's `vcs.review` APPROVE receipt is at the current head;
  - the host shows that reviewer account's approval of the head;
  - every check run on the head succeeded, with none pending;
  - where the registry sets `require_up_to_date`, the host's compare of the base branch with the head shows the head is not behind (`behind_by == 0`); otherwise it is refused with `merge_behind_base` ([amendment 2026-11-22](decisions/037-coding-and-vcs-operations.md#amendment-2026-11-22-merging-needs-an-up-to-date-branch-where-the-registry-says-so)). The refusal tells the developer to bring the base into the branch, push, wait for green checks and a new approval at the new head, then merge again. The receipt then records `up_to_date: true` and the `base_sha` it compared against;
  - the host reports it mergeable.

  Each refusal has its own code (`merge_not_opener`, `merge_approval_stale`, `merge_checks_pending` and the others). An interrupted merge is `outcome_unknown` until the reconcile endpoint reads the pull request. Grant `vcs.merge` only to the pool whose members open the changes.
  The team lead resolves a change whose holder changed without the supervisor: `vcs.hand_over` (`repo`, `number`, `agent_id`, `client_key`) names the member who may merge it from now on (`vcs.merge` reads the newest hand-over receipt in place of the opener), and `vcs.close_change` (`repo`, `number`, `reason`, `client_key`) closes it without merging, with the reason as a comment. Both need their own grant plus `repo:<alias>`, run in the `vcs-close-change` and `vcs-hand-over` workers, and are exactly-once per `client_key`. Grant them only to the team lead. A `vcs.hand_over` with a `record_id` is the evidence a collection transition can cite to set the record's change (the team kit's `repoint`).
  `vcs.open_change` refuses a second open pull request for a work record (`change_exists`): the record is the `record_id` or the one the head branch names (`agent/<group>/<record_id>-...`; a `mock-` branch never counts), checked against the kernel's receipts and the host's open pull requests (at most 100, newest first).
- **Content gate.** Every push, pull request, comment and review passes the kernel's content gate first (ADR-037 slice 6): a push's added lines and commit messages, and every text field. Without a configured gate these operations refuse (`content_gate_unavailable`) and send nothing.
- **Credentials.** `{"kind": "personal_access_token", "expires_on": "<YYYY-MM-DD>"}` is the provider for now (ADR-037 question 7): a fine-grained personal access token, limited to the registry's repositories, stored as the `vcs` profile's root-only credential file, which systemd loads into each worker unit. The worker reads it for each call and uses it only for that call's HTTP header and push. The kernel never reads it, and it never appears in arguments, tool results, receipts, the store, job documents or logs. From `expires_on` on, every call is refused with `credential_unavailable` and nothing is sent, so rotate it before then. `profile_credential` is the same without the expiry check, and the test provider (`{"kind": "test", "token": ...}`) is for fakes and tests. A GitHub App with per-call installation tokens is the documented upgrade and is not built. The token path has run against the fake host only: check `vcs.check_repository` and run the Debian checks before pointing a team at a real repository.
- **Identities.** `{"kind": "personal_access_tokens", "tokens": {<name>: {"expires_on": ...}}, "default": <name>, "pools": {"<group>.<pool>": <name>}}` gives different callers different repository-host accounts. Each token is a named credential of the `vcs` profile (`credentials: {<name>: <path>}`). The worker picks one per call from the kernel-resolved member id, never from an argument. Use it for a reviewer pool whose approvals must come from an account other than the pull requests' author. As installed in the kit, `pools` is empty: everyone uses `github-author`.
- **Reviewing.** `vcs.read_change` with `diff: true` also returns the pull request's diff ([ADR-037 amendment 2026-11-21](decisions/037-coding-and-vcs-operations.md#amendment-2026-11-21-reviewers-read-the-diff)). It lists the changed files, then gives per-file patches from `diff_offset`. Each patch is capped at 12 KiB and all of them at 32 KiB, and the whole output stays within the receipt's 64 KiB. Cut patches carry a truncation marker, `next_offset` pages through the rest, and binary or host-omitted files are listed, not shown. To read a large file whole, pass `patch_offset: 0` and then, on each call, `diff_offset: next_offset` and `patch_offset: next_patch_offset` until `next_offset` is `null` ([amendment 2026-11-22](decisions/037-coding-and-vcs-operations.md#amendment-2026-11-22-reviewers-read-a-large-file-whole)). Pages then cut on line boundaries and resume inside the same file; without `patch_offset`, each patch is cut at 12 KiB and paging moves to the next file, as before. Patches are untrusted data, with credential-shaped strings scrubbed. It needs no grant beyond `vcs.read_change` and `repo:<alias>`.
- **Readiness.** `vcs.check_repository` reports whether the repository's rules hold on the default branch: one approving review, approval of the last push, no force push and no deletion. It also reports whether pushes are allowed only under the agent prefix. It also reports `require_up_to_date`, so a waiver with no up-to-date guard is visible; the team kit's `status` prints both. It lists what is missing and changes nothing; check it before pointing a team at a repository.
- **Recovery.** An interrupted push, pull request, comment or review is `outcome_unknown`. `POST /v0.2/tasks/<id>/operations/<operation_id>/reconcile` reads the host (the branch head, the pull request for the head, or the comment or review marker) and settles it without sending again.

## Content gate

The content gate ([ADR-037](decisions/037-coding-and-vcs-operations.md) decision 4) checks what an operation sends to a repository host before it sends it. Configure it under `content_gate` in the service configuration:

- `gitleaks_binary` and `gitleaks_sha256`: the pinned Gitleaks binary and its digest. `python3 packaging/fetch_gitleaks.py <dir>` downloads it, checks the release archive and prints both. The Debian package does not ship it.
- `gitleaks_config` (optional): a Gitleaks TOML file. Gitleaks's built-in rules apply without one.
- `denylist_file` (optional): one case-insensitive term per line, or `re:<pattern>`, with blank lines and `#` comments ignored. Keep it private (mode `0600`, owned by the kernel account). Terms are never logged or echoed: a finding names only `denylist:<line>`.
- `notify_supervisor` (default true) mails the run's supervisor on a refusal. `timeout_seconds` (1–300, default 30) bounds one scan.

The gate fails closed. A finding fails the call with `content_refused`. A missing or misconfigured gate, or a scanner that fails, fails it with `content_gate_unavailable`. A refused call's matching argument strings are replaced in its receipt, in the task's bound request and in a held approval's frozen intent, with `{"redacted": "content_refused", "sha256", "bytes"}`; digests are kept. Service connections use `secure_delete`, and a refusal truncates the write-ahead log. Confined workers reach the gate through a per-call loopback callback, so its configuration and denylist never enter the sandbox; a profile that cannot reach the loopback endpoint is refused with `content_gate_unavailable`.

## External email

The `cardea-email-ops` package installs `email.send`, which lets an agent role email a person outside Cardea, and its reply poller ([ADR-039](decisions/039-external-email-operations.md)). It runs in process. Install `descriptors/email.send.json` under `operations_dir` and the package in the service's environment.

- **Configuration.** `CARDEA_EMAIL_CONFIG` (default `/etc/cardea/email.json`) is a private file (mode `0600`, owned by the kernel account). It holds no secret, but it holds the real addresses, so it never goes into a repository. Its sections:
  - `transport`: either `{"kind": "agentmail", "inbox_id", "api_key_file"}`, or `{"kind": "smtp_imap", "from_address", "message_id_domain", "smtp": {...}, "imap": {...}}`. Each endpoint has `host`, `port`, `security` (`tls` or `starttls`), `username` and `password_file`, and `imap` also has `folder` (default `INBOX`), an optional `sent_folder` and `authserv_id`: the receiving server's id in its `Authentication-Results` header (for example `mx.google.com`). Without `authserv_id`, every IMAP reply's sender is unknown and the reply is dropped. Either transport also takes `accept_unauthenticated` (default false), which accepts replies whose sender is not authenticated. It weakens the check to the forgeable From header, so set it only for a server that writes no verdicts.
  - `recipients`: alias → address.
  - `roles`: `"<group>.<pool>"` → `{"recipients": [aliases], "rate_limit": {"count", "window_days"}}`.
  - `max_reply_bytes`.

  The key and password files are private files of their own, read for each call. [`examples/teams/dev-team/email.json`](../examples/teams/dev-team/email.json) shows the shape with placeholders.
- **Authority.** A role needs `email.send` in its pool's grants and `run.operations` (the team definition). Which aliases it may write to, and how often, is set only in the host file. Anything else is refused before sending: `recipient_not_allowed`, `rate_limited`, `content_refused`, an attachment code (`attachments_too_many`, `attachment_too_large`, `attachments_too_large`, `attachment_invalid`, `attachment_type_mismatch`, `attachment_external_reference`), `credential_unavailable`, or `provider_refused` when the provider rejects the message.
- **Replies.** The kernel polls each send of the last 14 days every 5 minutes (the descriptor's `replies`). No inbound endpoint or webhook is involved. A reply from the alias's address on that thread arrives in the sending member's mailbox, so give the pool `mailbox.inbox` context, and its next run reads it as untrusted data. A reply is accepted only when its sender is authenticated: a DMARC pass, or an SPF or DKIM pass aligned with its From domain, as reported by AgentMail or by the configured receiving server. Replies from anyone else, without an authenticated sender (`unauthenticated`, `authentication_unknown`), or marked spam, are dropped and counted. Their content is never stored or shown. Count them with `SELECT json_extract(payload,'$.reason'), COUNT(*) FROM events WHERE event_type='operation.reply_dropped' GROUP BY 1`. The poller logs only counts.
- **Inbound mail (off by default).** To let a listed person email the team's inbox with a new message, not only a reply, add an `inbound` section to the host file: `{"from": [aliases], "deliver_to": {"namespace", "pool": "<group>.<pool>"}, "rate_limit": {"count", "window_days"}, "max_bytes" (default 8192), "window_days" (default 7)}`.
  - **When it runs.** Each reply poll also reads new mail on no Cardea thread, but only from those aliases' addresses.
  - **Accepted mail.** Mail that passes the same sender authentication goes once, keyed by its Message-ID, to the pool's mailbox as untrusted data from that alias, and wakes the pool like any mail. Its receipt is an `operation.inbound_delivered` journal row.
  - **Rejected mail.** Another sender, an unauthenticated or unknown verdict, spam, text over `max_bytes`, or anything past the rate limit is never delivered. It is recorded once as `operation.inbound_dropped`, with the sender's domain and the reason only.
  - **Counting rejections.** `SELECT json_extract(payload,'$.reason'), COUNT(*) FROM events WHERE event_type='operation.inbound_dropped' GROUP BY 1`.
  - **Answering.** The role answers with `email.send` to the alias, which starts a new thread whose replies are polled as usual.
  - **IMAP reads.** IMAP fetches only messages whose `From` names a configured address. AgentMail opens only those in full.
- **Mailbox access.** With SMTP/IMAP, the operation reads only messages whose `In-Reply-To` or `References` name a Cardea Message-ID, in a folder opened read-only, and never changes a flag. A mailbox or app password usually grants the whole mailbox, so that narrowing is the only guard: prefer a dedicated mailbox. AgentMail gives the team its own inbox.
- **Recovery.** An interrupted send is `outcome_unknown`. The reconciler looks for it at the provider without sending: by its label with AgentMail, or in `sent_folder` with IMAP. Without a `sent_folder`, an interrupted SMTP send stays uncertain until you settle it by hand.

## Credentials, the model proxy and HTTP egress (ADR-043)

Agents get grants, never keys ([ADR-043](decisions/043-per-principal-credentials-and-model-proxy.md)). The host owner names secrets and binds them to purposes per principal; the kernel resolves the most specific binding for one call from identity it already knows (the task's agent, its group and pool from the member table, and the supervisor and namespace it is bound to), never from an argument. A binding chooses which key pays for a call the caller may already make; it grants nothing.

```json
"credentials": {
  "secrets": {
    "owner-a-api":    {"file": "/etc/cardea/credentials/owner-a-api"},
    "team-api":       {"file": "/etc/cardea/credentials/team-api"},
    "gh-reviewer":    {"name": "github-reviewer"}
  },
  "bindings": [
    {"purpose": "model:anthropic", "supervisor": "owner-a", "secret": "owner-a-api"},
    {"purpose": "model:anthropic", "pool": "cardea.dev", "secret": "team-api"},
    {"purpose": "vcs:review", "group": "cardea", "secret": "gh-reviewer"},
    {"purpose": "model:anthropic", "default": true, "secret": "team-api"}
  ]
}
```

- **Secrets.** A `file` secret is an API key or token in a private file the kernel reads (mode `0600`, owned by the service user, not a symlink, at most 256 KiB), for one call at a time: rotating a key is replacing one file. A `name` secret is a credential a worker profile loads (`$CARDEA_CREDENTIALS/<name>`); the kernel never reads it and passes only the name. `vcs` and `vcs:review` bindings name profile credentials; the other purposes name files. Start-up refuses a file that is not private. **A Claude subscription (OAuth) token is never a secret**: a secret with `kind: oauth_token` is refused at load, with the reason below.
- **Bindings.** Each has one selector: `agent`, `pool` (`<group>.<pool>`), `group`, `supervisor`, `namespace` or `default: true`. A `pool` or `group` binding also names the `namespace` of its group (`{"pool": "cardea.dev", "namespace": "prod"}`), because a group's name is unique only within a namespace; `agent` and `supervisor` name global principals. The first match in that order wins. `vcs:review` asks for its own binding first and then the `vcs` one. Sharing a key with another team is a grant change (the operation, harness or upstream), never a copy of the key.
- **Without a binding.** A purpose with no binding for the caller falls back to what chose before: an operation's own configuration (the `vcs` file's `pools` and `review_pools`, the email transport's key file). The model proxy and HTTP egress have no such fallback and refuse with `credential_unbound`.
- **Operations.** A descriptor's `credential` field names its purpose. The kernel records the chosen secret's name (never its value) in the receipt, and a reconciler uses the key the call used. A confined `vcs` worker reads `$CARDEA_CREDENTIALS/<name>` and refuses a name its profile did not load (`credential_unavailable`). The in-process email handler reads the kernel secret for `send` and for `find_sent`; replies are still polled with the transport's own key.
- **Model proxy.** A harness with `model_proxy: true` (or `agent_session.model_proxy` with its `price`) reaches the model only through its per-attempt tool endpoint: the session's `ANTHROPIC_BASE_URL` is the endpoint. `credentials.model_upstream` is the provider's base URL (default `https://api.anthropic.com`). Each model of the harness needs a price (USD per million tokens; cache prices default to a tenth and a quarter more than the input price): the proxy meters every call at it and refuses a model it does not list. What the session holds decides the mode:
  - **API key (recommended).** The session holds no key (a harness with no credential, in a profile with `"model": "proxy"` and no credential: the kit's `claude-proxy`). `ANTHROPIC_AUTH_TOKEN` is the attempt token; the proxy drops that bearer and adds the key bound to the caller (`model:anthropic`) as `x-api-key`; a caller with no binding is refused (`credential_unbound`). This is the only mode that keeps the key out of the session, so it is the one to use for hosts that run several agents or teams.
  - **Subscription token (pass-through).** Anthropic's terms say a service "may not collect, store, or intermediate Claude.ai credentials or session tokens" ([legal and compliance](https://code.claude.com/docs/en/legal-and-compliance)), and the only documented gateway path for subscriptions is pass-through ([gateways and subscriptions](https://code.claude.com/docs/en/llm-gateway)). A session that holds its own token (the harness's `oauth_token` credential, or the one its profile loads) keeps it exactly as before: `CLAUDE_CODE_OAUTH_TOKEN` is set, `ANTHROPIC_BASE_URL` points at the endpoint, and the attempt is proved by `x-cardea-attempt` (sent through `ANTHROPIC_CUSTOM_HEADERS`). The proxy checks the attempt, meters the call, enforces the budget, and forwards the session's `Authorization` and `anthropic-beta` unchanged; it never reads, adds or replaces a token and consults no binding. The token stays in the session's environment, as it does without the proxy. The profile keeps `"model": "proxy"` with that one credential and no route to the provider. A host whose sessions all hold their own token needs no `credentials` configuration.
  - **Checks on every request.** The attempt proof (bearer or header), its lease, `models.invoke` and the `harness:<id>` grant under the live ceiling, the model's price, for an API-key session its binding, and a hold against the run's budget: the call is held at an estimate in the kernel (its request's bytes at three per token at the input price, plus its `max_tokens`, at most 8,192, at the output price) until it is settled, and is admitted while the run's recorded spend plus the other calls' holds is under `max_cost_usd`. Concurrent calls therefore cannot all pass one check once their holds use the budget up. The session's own output limit is not changed, so a long answer is paid for as it arrives and can overshoot the budget by what it costs beyond its hold, typically one long response. The call must authenticate as the mode the session started in (`credential_mismatch`). A refusal answers `403` with an Anthropic-shaped `permission_error` and `x-should-retry: false` and sends nothing upstream, so the harness stops instead of retrying. A call in flight when the budget runs out completes: the overshoot is one call.
  - **Claude Code's gateway contract.** The proxy matches `/v1/messages` on its path (Claude Code adds `?beta=true`, which is forwarded), serves `/v1/messages/count_tokens`, answers the `HEAD /api/hello` warm-up, forwards every request header and the body unchanged (no allow-list of `anthropic-beta` values or others), and returns the provider's response unbuffered, SSE `ping` events, `x-should-retry`, `retry-after`, `anthropic-ratelimit-*` and error bodies untouched. Only the account's organization id, cookies and connection headers are not returned. Keep `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1` (the session adapter sets it): a few checks call `api.anthropic.com` directly, not through the proxy.
  - **Settlement.** A call whose response carried its final usage settles at what it reports. A stream the provider cut, that ended before its final `message_delta`, or that the session abandoned settles at the larger of its hold and the usage seen (outcomes `upstream_cut`, `usage_incomplete`, `interrupted`), and an attempt that ends with calls still in flight is charged what they may cost.
  - **Metering.** One `model_calls` row and one `model.called` journal event (namespace `kernel.credentials`) per request: task, attempt, model, the binding's secret name, input, output, cache-read and cache-write tokens, cost, status, outcome and duration, without content. Usage is `message_start`'s plus the final `message_delta`'s (its counts are cumulative). An attempt the proxy served costs the sum of its rows, in place of the figure the harness reports, and settles into the group and pool spend accounts. The provider's invoice is the truth; the cost is an estimate from tokens at your prices.
  - **A sample check.** `SELECT attempt, model, secret, input_tokens, output_tokens, cost_usd, outcome FROM model_calls WHERE task_id = '<task>'`.
- **HTTP egress.** `egress.upstreams` names HTTP APIs: `base_url` (`https`), the header to set (`Authorization: Bearer {secret}` by default), allowed `methods` (`GET` and `HEAD` by default) and `paths` prefixes, `max_request_bytes` (1 MiB) and `max_response_bytes` (8 MiB). A run holding the grant `http:<upstream>` calls `<endpoint>/http/<upstream>/<path>` with the attempt token as its bearer; the kernel checks the grant under the live ceiling on every request, applies the rules, adds the bound key, drops the session's own `authorization`, `cookie` and `x-api-key`, removes the key from anything the upstream returns, and records an `egress_calls` row and an `egress.called` event (method, path, status and sizes; no content). Redirects are not followed. These calls are authority-checked and recorded, not reconciled: an effect that must happen once belongs in an installed operation.
- **Workspace sessions.** A session in a `workspace` profile (ADR-042) reaches the tool endpoint on a Unix socket its unit bridges to `127.0.11.1:18211`, so its `ANTHROPIC_BASE_URL` is `http://127.0.11.1:18211` and its egress route `http://127.0.11.1:18211/http/<upstream>/...`. The kit's `workspace` profile follows the `session` rules: it loads the subscription token (pass-through, decided by the profile the run uses) with `"model": "proxy"`, and its squid port allows the package registries only; a profile without a credential is an API-key session. The attempt's token opens the tools, uploads, model and egress routes; the commands token (`POST /commands`) opens only that route, and no other token opens it.
- **Network.** The model proxy and the egress route make their calls from the kernel process, not from a confined worker: the kernel needs outbound HTTPS to the model provider (`api.anthropic.com`, or `credentials.model_upstream`) and to each egress upstream. The kit's kernel unit sets no network restriction and its firewall (small-host step 1) limits only inbound ports, so nothing changes there; a host that also restricts the service's outbound traffic must allow those hosts. The `session` and `claude-proxy` profiles' squid ports no longer carry model traffic. `teamsetup` does not touch the host's firewall or the kernel's network, so a host with an outbound filter needs the rule added by hand.
- **Journal bound.** Past 100 refusals in one attempt (`REFUSAL_ROWS`), further refusals are counted in one `refusals_suppressed` row of `model_calls` or `egress_calls` (its `calls` column) instead of a row and an event each.
- **Not covered.** OpenCode and `code.session` still hold their model credential.

## Receipt export to MLflow (ADR-041)

The kernel can export each settled operation receipt as one OpenTelemetry trace over OTLP/HTTP, so that a self-hosted MLflow server can run LLM judges on it ([ADR-041](decisions/041-receipt-trace-export-and-gate-judges.md)). This is quality monitoring only: export never blocks or changes a call, and nothing a judge writes reaches grants, approvals or task state. Configure it under `receipt_export` in the service configuration:

```json
"receipt_export": {
  "endpoint": "http://127.0.0.1:5000/v1/traces",
  "headers": {"x-mlflow-experiment-id": "<experiment id>"},
  "authorization_file": null,
  "include_content": false,
  "content_bytes": 4096,
  "mlflow_trace_tags": true,
  "batch": 200,
  "timeout_seconds": 5
}
```

- **Off by default.** Without `receipt_export` nothing is exported. The minute tick sends up to `batch` (1–1000) receipts after the existing trigger, journal, approval and window steps, so a slow or failing export never delays them. A failure is logged as `receipt export failed` (or `read failed`, `skipped`) with the exception's class name only, never its message, and retried on the next tick. A pass still running when the next tick fires makes that tick skip.
- **Endpoint.** `https`, or `http` to `127.0.0.1`, `::1` or `localhost` only. The URL takes no credentials, query or fragment. `headers` are plain headers (at most 8). An `Authorization` header is refused there: put its whole value in `authorization_file`, a private file (mode `0600`, owned by the kernel account) that is checked at startup like other private files.
- **Content is opt-in.** By default a trace carries metadata only. `include_content: true` adds each call's arguments and result, and the run's objective, each capped at `content_bytes` (256–16384). That content is then also visible to the judge's model provider.
- **Trace tags.** With `mlflow_trace_tags: true`, every `cardea.*` dimension (operation, effect class, namespace, group, pool, agent, model and the rest) also becomes a filterable MLflow trace tag, for example `` tags.`cardea.agent.pool` = 'web-team.dev' ``.
- **Dependencies.** Export needs the pinned `opentelemetry-sdk` and `opentelemetry-exporter-otlp-proto-http` packages. The updater does not install new dependencies, so run `uv sync` in `apps/api` (or install the package release that carries them) before enabling export. If they are missing, the kernel logs `receipt_export_unavailable` once at startup and runs with export off.
- **No backfill.** When export is first enabled, the exporter starts from the newest existing event. Receipts settled before then are never exported. Judging that history in batch with `mlflow.genai.evaluate` needs it exported some other way, which Cardea does not do.

### Command records and `command_rules` (ADR-042)

A workspace session has a shell and file tools that no operation receipts. Cardea records every tool call of such a session itself: hooks in the session worker (`PreToolUse`, `PostToolUse`, `PostToolUseFailure`) send one record per call to the attempt's tool endpoint (`POST /commands`, under a bearer token that only the worker holds: the agent's shell has the tool token, which does not open this route), and the kernel stores them in `run_commands` under the attempt's lease, assigning `seq` and the receive time. A record holds the tool, its input (the command for `Bash`, the path for file tools, compact JSON for the rest; credential-shaped text replaced; the kernel keeps the first 2 KiB, with a truncation flag), whether it failed, the exit code of a failed `Bash` call, duration, output size and the output's SHA-256. Calls of the run's own Cardea tools are recorded too, marked `mcp`, without their input: their receipts hold the arguments. An attempt keeps at most 10,000 records; later ones are dropped and counted. Recording never blocks or changes a tool call, and a failure to record is logged and ignored.

- **Reading them.** `GET /v0.2/tasks/{id}/run` carries `commands_total`, `commands_flagged` and `commands_dropped`; `GET /v0.2/tasks/{id}/run/commands` pages the records in order, under the same `tasks.inspect` access as the run view.
- **Flags.** `command_rules` lists host-owner rules; the kernel evaluates them when it stores a record and writes the names of the rules that match into the record's `flags`. A rule is `{"name", "tool" (optional, an exact tool name), "pattern"}`; the pattern is a Python regular expression of at most 512 characters, searched in the record's input text, and is compiled when the configuration loads (an invalid one stops the start). Rules are observations: nothing is refused or changed. They see up to 16 KiB of a command, which is more than the 2 KiB stored; a longer input also gets the built-in flag `input_oversized` (a rule cannot take that name). The agent controls that text, and can kill the worker and lose its last two seconds of records, so a flag is evidence, not a barrier.

```json
"command_rules": [
  {"name": "credential-read", "pattern": "/run/cardea/credential"},
  {"name": "push-attempt", "tool": "Bash", "pattern": "\\bgit push\\b"}
]
```

- **Export.** With `receipt_export` configured, the minute tick also exports command records, as its own step after the receipt export, through its own cursor (`command_export_cursor`) and with the same rules: up to `batch` records per tick, sent at least once with stable IDs, the cursor moved only after a successful send, nothing backfilled. Each record is one `execute_tool <tool>` span in its own trace, with the run's dimensions (agent, group, pool, harness, model, instructions digest, namespace, task) and `cardea.command.flags` (comma-separated, absent when none), `cardea.command.failed`, `cardea.command.exit_code`, `cardea.command.duration_ms`, `cardea.command.output.bytes` and `cardea.command.mcp`. The span ends when the kernel stored the record, so its time is as late as the session's last batch (about two seconds). `include_content: true` adds the input as `gen_ai.tool.call.arguments` and the output digest as `cardea.command.output.sha256`, each capped at `content_bytes`; `mlflow_trace_tags` mirrors the dimensions and never that content.

### Running MLflow next to the kernel

Run a self-hosted MLflow server on the same host, bound to loopback, with a SQLite or PostgreSQL backend store:

```sh
MLFLOW_CRYPTO_KEK_PASSPHRASE=<private passphrase> \
mlflow server --host 127.0.0.1 --port 5000 \
  --backend-store-uri sqlite:////var/lib/mlflow/mlflow.db \
  --default-artifact-root /var/lib/mlflow/artifacts
```

Create an experiment and point `endpoint` at `http://127.0.0.1:5000/v1/traces`, with its id in the `x-mlflow-experiment-id` header. Set `MLFLOW_CRYPTO_KEK_PASSPHRASE` on the MLflow server before creating any gateway secret. Without it, MLflow encrypts gateway keys with a default passphrase and logs a warning. Store the passphrase like any other host secret, outside the repository.

### Judges

Judges, their sampling and their model endpoints are MLflow configuration, not Cardea configuration.

- **Gateway models only.** Automatic evaluation runs only judges whose model is an MLflow AI Gateway endpoint (`gateway:/<name>`). The provider key is stored encrypted in the MLflow server, never in Cardea. Create the gateway endpoint first (the fit scripts in [`experiments/receipt-export-fit`](../experiments/receipt-export-fit/README.md) show one way), then the judge:

  ```python
  from mlflow.genai.judges import make_judge
  from mlflow.genai.scorers import ScorerSamplingConfig

  judge = make_judge(
      name="tool_call_quality",
      instructions="... {{ inputs }} ... {{ outputs }} ...",
      model="gateway:/<name>",
      feedback_value_type=int,
  )
  registered = judge.register(experiment_id=experiment_id)
  registered.start(
      experiment_id=experiment_id,
      sampling_config=ScorerSamplingConfig(
          sample_rate=0.2,
          filter_string="tags.`cardea.operation.effect` = 'effect'",
      ),
  )
  ```

  The filter needs `mlflow_trace_tags: true`.
- **What they score.** One trace per receipt. The server runs started judges about once a minute, after a trace-completion buffer (300 s by default). A judge scores only traces that arrive after it is started; it never backfills. Filters match tag values as exported, so a state filter is lowercase: `` tags.`cardea.receipt.state` = 'failed' ``.
- **Verdicts.** Each verdict is an MLflow assessment on the trace, in MLflow's own store. Cardea never reads them back.

## Error codes

[Error codes](error-codes.md) lists every code an API request can answer with, and every failure code a receipt or task can record, with its HTTP status and meaning. It is generated from the source (`make error-codes`), and a test keeps it current.

## Throwaway test environments

The `cardea-env-ops` package installs `env.try` ([ADR-038](decisions/038-throwaway-test-environments.md), the process tier).

- **The call.** `{repo, commit, scenarios, rerun?, record_id?}`:
  - `repo` is a repository alias;
  - `commit` is a full 40-hex object ID; branches and short IDs are refused;
  - `scenarios` are names from the alias's `environment` catalog in the repository registry. Callers never send a command, a path or a URL.
- **Authority.** The call needs `env.try` and `repo:<alias>` in the caller's live ceiling.
- **Confined.** It runs in the `try` worker profile, so it needs host execution and the root helper. See [deploy/small-host/README.md](../deploy/small-host/README.md), section 4, step 10. The commit's code is untrusted: the profile reaches only the listed package indexes and holds no credential.
- **Evidence.** The result carries:
  - `passed`;
  - each scenario's `outcome`, exit code, duration and scrubbed log tail of at most 4 KiB;
  - artifacts, at most 512 KiB each, 2 MiB and 16 files in all, stored as objects.
- **Gating records.** Require a passing run on a transition with `requires_receipt: {operation: env.try, in: same_task, result: "result.passed == true"}`. Pass the record's ID as `record_id` so the receipt names the record.
- **Reuse.** The same commit and scenarios within 24 hours return the first result (`cached: true`, `cached_receipt_id`), and nothing runs. The comparison also covers the worker profile, the catalog and the toolchain image.
  - `rerun: true` runs again, at most 3 times per commit per day (`429 env_rerun_limit`).
  - An identical call while one runs is refused with `409 env_run_in_progress`; retry later.
- **Toolchain.** `make try-toolchain` builds and pins the image; `cardea-try-toolchain.timer` refreshes it weekly.


## Running checks from a developer session

A developer session in the `session` profile has no `uv`, `pytest`, `ruff` or `mypy`, and `pip` fails on the egress proxy's CA bundle. Do not work around either: do not install tools by hand, point `pip` at another index, disable certificate checks or widen the session's egress. The supported path there is `env.try`, which runs the checks in the `try` profile with the pinned toolchain image (`uv` included) and the allow-listed package indexes.

A member with a workspace under the `workspace` profile ([Workspace sessions](#workspace-sessions), ADR-042) has the toolchain image on its `PATH`, the CA bundle and the package registry, so it runs `make test-changed`, the repository's lint and type check and `cardea-preview` itself, as fast as on a laptop, and calls `env.try` once on the head it pushes for review and once on the head it merges. Its own results are its claim and never satisfy a gate; the scenarios below are what `env.try` runs.

- **Scenarios.** The repository's `environment` catalog ([`cardea/repositories.json`](../deploy/small-host/cardea/repositories.json)) names one scenario per check:

  | Scenario | Runs | Same as |
  |---|---|---|
  | `lint` | `make lint` | CI lint |
  | `typecheck` | `make typecheck` | CI mypy |
  | `api-test` | `make api-test` | the backend test suite |
  | `check` | `make check` | lint, typecheck and the backend tests that need no TCP loopback, in one call |

- **Run.** Push the work to a branch, then call `env.try` with `repo`, the branch head's full 40-hex `commit`, and `scenarios: ["lint", "typecheck", "api-test"]`. Read `passed` and each scenario's `log_tail` in the result. The session needs `env.try` and `repo:<alias>` in its ceiling; ask the supervisor if it lacks them.
- **`check`.** One scenario for merge-check automation to require: `scenarios: ["check"]`. It runs lint, typecheck and `pytest -m "not loopback"` (tests marked `loopback` bind or connect over TCP and stay in `api-test`), every step even after a failure, with the same tier, toolchain image, egress and confinement as the scenarios above. The log tail ends with each step's exit status, the failing test ids (up to 20, the rest counted) and `check: FAIL (exit N)` or `check: PASS (exit 0)`; `passed` is false and `exit_code` is non-zero when anything failed. Under `check` a test that is not marked `loopback` fails by name if it opens a TCP socket, so mark new tests that need loopback with `@pytest.mark.loopback`.
- **Targeted tests.** Callers send no command, so a session cannot pass a pytest path. For a narrower run, the host owner adds a scenario to the catalog with a fixed argv (for example `["/usr/bin/make", "kernel-test"]`). Run the full `api-test` before review.
- **Cost.** Results are cached for 24 hours per commit and scenario set; commit again, or use `rerun: true` (3 a day), to run anew.
- **Locally.** Where `uv` is installable (a workstation, not a confined session), `make lint`, `make typecheck` and `make api-test` run the same checks.
- **Not available.** If the call answers `env_toolchain_missing` or `env_tier_unavailable`, the host has not completed [step 10](../deploy/small-host/README.md) (`make try-toolchain`); report it to the host owner, and state in the review that checks were not run.

## Retention and deletion

Task, object, event, provenance, budget, receipt and idempotency history is retained for the lifetime of a store. Host payload cleanup is recoverable and retains reconciliation tombstones. Partial history or tombstone garbage collection is unsupported because deleting it could destroy evidence or permit duplicate effects.

For automatically named SQLite maintenance snapshots, stop the service and run:

```sh
runuser -u cardea-kernel -- cardea prune-backups --config /etc/cardea/config.json --keep 3 --days 7
```

This previews eligible generated filenames. Add `--apply` to delete them. A snapshot must be older than the chosen age **and** outside the newest minimum count. The command refuses symlinks and active-service access. It never deletes the live database/WAL, user-named backups, forensic recovery directories, task data or host tombstones. Three copies/seven days is a starting policy for generated snapshots; no scheduled deletion is installed.

Whole-store decommissioning is an explicit host-owner operation: stop and reconcile work, revoke provider enrollment and credentials, retire every retained backup/forensic copy and then retire storage. Package removal preserves accounts, configuration and data. Unlinking files is not secure erasure; use the actual storage/encryption provider's erasure guarantees where required. Do not introduce real sensitive data without an appropriate lifetime-retention and decommissioning policy.
