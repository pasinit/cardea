# ADR-034: Agent Groups, Shared Records, State Machines and Mailboxes

- **Date / owner / milestones:** 2026-11-08; runtime and API maintainers. Builds on [ADR-023](023-installed-operation-registry.md) (installed operations), [ADR-024](024-time-triggers.md) (time triggers), [ADR-026](026-effect-idempotency-and-reconciliation.md) (effect scopes), [ADR-027](027-agent-runs.md) (agent runs), [ADR-029](029-supervisor-schedules-expectations-and-run-evidence.md) (supervisor-managed triggers, expectations), [ADR-031](031-agent-run-context-operations.md) (context operations), [ADR-033](033-pluggable-agent-harnesses.md) (harnesses), [ADR-035](035-event-triggers.md) (event triggers, selected, slice 1 implemented) and [ADR-036](036-approval-waits.md) (approval waits, selected, implementation pending). Relates to roadmap M8.
- **Status:** selected and implemented; nothing is verified on Debian. The lead approved this design on 2026-11-09, and the owner may veto.
  - **Implemented:** all eleven slices (2026-11-09 to 2026-11-16): collections and records, claims, state machines, agent groups, mailboxes, context sources, journal triggers, draining and deletion, spend and windowed expectations, approval-gated transitions, and the reference package with examples; the [team overview amendment](#amendment-2026-11-16-team-overview); and the [2026-11-17 amendment](#amendment-2026-11-17-only-progress-renews-a-claim), under which only progress renews a claim. See [Implementation status](#implementation-status).
  - **Portable tests only:** all of it. Acceptance tests 1–10 have portable tests (see [Verification](#verification)). No fit test below has run.
  - **Verified on Debian:** nothing yet. Acceptance tests 3–5 must also run there with a real daemon restart; see the [Debian acceptance checklist](../acceptance/debian-adr-034-037.md).
  - **History.** It was reworked on 2026-11-08 at the lead's and owner's direction. The first version made "team" a kernel concept, with roles, role relations and a fixed work-item lifecycle; that baked one workflow into the kernel and is withdrawn. This version has only generic primitives. Review decisions are recorded under [Carried decisions](#carried-decisions) and [Decisions settled in review (2026-11-09)](#decisions-settled-in-review-2026-11-09).
- **Affected components:** [tasks and scheduler](../components/tasks-scheduler.md), [delegation and messaging](../components/delegation-messaging.md), [events and inputs](../components/events-inputs.md), [identity and capabilities](../components/identity-capabilities.md), [resource budgets](../components/resource-budgets.md), [agent runtime](../components/agent-runtime.md).

## Requirement

Cardea should run long-lived sets of agents that cooperate on shared work: a software team, an operations desk, a research group, a discretionary trading desk. **The kernel must know none of these.** A "team" is a composition of three things:
- generic kernel primitives;
- configuration documents;
- an *operations package*: installed operations (ADR-023) that the deployment owns, for example a version-control operation or a broker operation.

Restructuring a team, or creating a different kind of team, must need no Cardea change.

The kernel needs five primitives:

1. **P1 Agent groups.** A declarative manifest that defines:
   - a set of agent principals, with replicas;
   - their grants, delegated under one supervisor's live ceiling;
   - their run templates and triggers (time triggers from ADR-024, events from ADR-035);
   - their budgets and expectations.

   Applying a changed manifest is safe for in-flight work and for removed agents.
2. **P2 Shared records with claims.** Named collections of versioned records, with any JSON Schema and any labels, and compare-and-set updates. An atomic claim carries a lease and a fencing epoch. Expired claims are swept and the record returns to the pool. A holder that is idle but alive keeps its claim.
3. **P3 Configurable state machines.** Each collection may declare its own states and allowed transitions. Each transition names the permission it needs, an optional guard, optional claim effects, optional receipt evidence and an optional ADR-036 approval gate.
4. **P4 Mailboxes.** Durable messages between principals, addressed to one instance, to any member of a pool, or to every member of a group.
   - A message is committed together with the sender's receipt.
   - It is delivered as context and consumed only when the receiving run succeeds; repeated failures send it to a dead letter.
   - Each message emits events that ADR-035 triggers can use.
5. **P5 Group context and spend.**
   - Bounded context blocks built from P2–P4, delivered as ADR-031 context sources.
   - Spend accounts for a group and for its pools.

Who may do what comes only from grants (ADR-010), guards on records and transitions, and ADR-036 approval rules. Nothing comes from named roles or relations.

**Trust boundary.**
- The supervisor is an authenticated principal.
- Group members are runtime-bound agent principals with no external identity. They act only through runs that Cardea admits.
- Record contents, message bodies, model output and inbound events are untrusted data. None of them can grant authority, change a manifest or a collection, or address a principal outside the namespace.

**Recovery.**
- A crash never leaves a record with two holders.
- A message is never lost, and is never consumed by a run that did not succeed.
- Manifest and collection changes converge through a restartable reconciler.

## Candidates and primary evidence

Checked 2026-11-08 against specifications, API references and release metadata. **No executable fit test has run**; each "fit" below is from the source and says so.

### P1 Group manifest

| Candidate | Version, licence | Fit | Gaps |
|---|---|---|---|
| [Kubernetes API conventions](https://github.com/kubernetes/community/blob/main/contributors/devel/sig-architecture/api-conventions.md); [StatefulSet](https://kubernetes.io/docs/concepts/workloads/controllers/statefulset/) | conventions at `main`; Apache-2.0 | `apiVersion`/`kind`/`metadata`/`spec`/`status`, `generation` and `observedGeneration`, server-side dry run, stable ordinal identity and highest-ordinal-first scale-down: the right shape and change semantics. | A convention, not something to embed; no API server on a single Debian host (ADR-018/030). Reuse the shape and semantics only. |
| Cardea `Provisioning` document | in tree | Already provisions principals, permissions and triggers. | Host-owner only and replace-all; ADR-029 rejected that for client-managed work. No replicas or drain. |
| [CrewAI](https://github.com/crewAIInc/crewAI) `agents.yaml` | 1.15.30 (2026-10-24), MIT | Declarative agent definitions. | An in-process framework that owns the loop and memory, which ADR-027/033 give to harnesses and the kernel; no authority, replicas or durability. Vocabulary only. |

### P2 Records and claims

| Candidate | Version, licence | Fit | Gaps |
|---|---|---|---|
| [GitHub Issues REST API](https://docs.github.com/en/rest/issues) | API `2022-11-28`; hosted, proprietary | Rich item model, assignees, labels, timeline, webhooks. | No conditional write on assignment (documented conditional requests cover reads), so no atomic claim; no lease; authorization outside the live ceiling. Not tested. |
| [Gitea issues API](https://github.com/go-gitea/gitea) | v28.2.0 (2026-10-18), MIT | Same model, self-hostable. | Same missing claim and lease; a second service and database. Not tested. |
| Cardea versioned objects (`objects.write` with expected version) | in tree | Compare-and-set, versions as history, namespace authority. | No query by field or state, no lease, no per-transition authorization. **Reused** for the version and compare-and-set semantics; records add the index, claims and transitions. |
| Cardea task leases and ADR-027 per-attempt lease checks | in tree | Unique holder, expiry, a monotonic identity checked before every mutation and tool call. | A lease covers one task. A claim must outlive a run. **Reused** as the model, with the holder being a principal. |

### P3 State machines

| Candidate | Version, licence | Fit | Gaps |
|---|---|---|---|
| [W3C SCXML 1.0](https://www.w3.org/TR/scxml/) (Recommendation, 2015) | W3C | A standard, declarative statechart format. | Hierarchy, parallel states and an executable-content language far beyond "which transitions are allowed for this record"; no maintained Python implementation found in this check. The flat subset is what is needed. |
| [`transitions`](https://github.com/pytransitions/transitions) | 0.9.3 (2025-07-02), MIT | A maintained Python state-machine library with states, transitions and conditions. | In-memory machines bound to Python objects; conditions are Python callables. The rules here must be data, checked inside a SQLite transaction with authority. The flat table below is smaller than adapting it. Not tested. |
| BPMN engines, Serverless Workflow (ADR-021, ADR-029) | various | Process orchestration. | Already rejected for single-step work in ADR-029. They would also add a second execution owner. A record lifecycle is not a process. |
| [CEL](https://github.com/google/cel-spec), as selected by ADR-036 | `common-expression-language` 0.10.0, selected by the ADR-036 slice-1 fit test | Side-effect-free, terminating expressions over JSON. ADR-036 already uses them for approval conditions. | **Reused** for guards, so Cardea has one expression language. |

### P4 Mailboxes

| Candidate | Version, licence | Fit | Gaps |
|---|---|---|---|
| A2A 1.0 `Message` (`messageId`, `role`, `parts`, `contextId`, `taskId`), SDK 1.1.5 pinned | Apache-2.0 | Standard message body and correlation fields. | Point-to-point delivery to a running agent endpoint. No store-and-forward when the recipient is not running, no pool addressing, no delivery as context. ADR-017 rejected a second A2A task store. **Reused for the body.** |
| DBOS `send`/`recv` (3.0.0) | MIT | Durable, topic-addressed delivery into a workflow. | Addressed to one running workflow. A principal's runs are separate, short-lived tasks. Not tested. |
| CloudEvents 1.0.2 (as ADR-035) | Apache-2.0 | Event envelope. | No durability or addressing. **Reused for emitted events.** |
| Transactional inbox/outbox | pattern | Atomic with the sender's effect; replayable. | A pattern; it is the custom part. |

### P5 Context and spend

| Candidate | Fit |
|---|---|
| ADR-031 context operations | **Reused as the delivery path.** Two amendments are needed: more entries per run with a byte budget (its own revisit trigger), and one built-in source that records delivery leases (decision 5.2). |
| ADR-015 reservation ledger | **Reused** for group spend; ADR-033 already meters cost. |
| Framework memories, external memory services | The agent decides when to recall them, so they are not guaranteed context. External memory stays available as ADR-031 context operations. |

## Decision

Compose them. Reuse Kubernetes' shape and change semantics, A2A message bodies, CloudEvents, CEL as selected by ADR-036, Cardea's object versions and lease model, the ADR-015 ledger, and the existing trigger, agent-run, invocation-core and context machinery. Five custom pieces remain, each justified by a gap above:
- the group reconciler;
- the record and claim tables;
- a flat transition table;
- the mailbox;
- the built-in context sources.

**The kernel contains no workflow vocabulary.** It has no roles, reviews, assignments, orders or states of its own.

### 1. Agent groups (P1)

```yaml
apiVersion: cardea/v1alpha1
kind: AgentGroup
metadata: {name: g1, namespace: ns-a}
spec:
  supervisor: sup-1                   # immutable; must equal the caller
  collections: [items]                # separate Collection documents this group uses (decision 2.1)
  spend: {usd: 50, window: day, timezone: UTC}
  pools:
    - name: worker                    # principals g1.worker.0 .. g1.worker.2
      replicas: 3
      grants: [objects.read, objects.write, models.invoke, "harness:default", "record:items/claim", ...]
      run:                            # an ADR-027 AgentRunRequest template
        instructions: "..."
        operations: [records.get, records.transition, vcs.open_change]
        context: [{operation: records.claimed}, {operation: mailbox.inbox}]
        harness: default
        model: model-a
        bounds: {max_turns: 30, max_cost_usd: 0.5, attempts: 2, timeout_seconds: 900}
        expect: [...]                 # ADR-029, unchanged
      triggers:
        - {schedule: {cron: "0 9 * * 1-5", timezone: UTC, misfire: skip}}
        - {event: {types: [cardea.mailbox.delivered, cardea.record.transitioned]}}
      spend: {usd: 10, window: day}
      expect_window: [{operation: records.transition, min: 1, window: day}]
      drain_timeout_seconds: 1800
```

1. **Ownership.** The manifest is managed by a supervisor, like ADR-029 triggers:
   - `PUT /v0.2/groups/{name}` applies it, `GET` returns spec and status, and `DELETE` removes the group.
   - `?dry_run=true` returns the plan and changes nothing.
   - The caller must be `spec.supervisor` and hold the new right `groups.manage` in the namespace.
   - Host-owner provisioning of groups is later work (carried decision 1).
2. **Members are principals.** Each replica is an agent principal `<group>.<pool>.<n>`.
   - It is bound to the kernel's runtime and has no external identity.
   - `groups.manage` may create principals of exactly that form in the supervisor's own namespace, and nothing else (carried decision 4).
   - Principals are disabled, never deleted.
3. **Authority.** A pool's `grants` are delegated permissions from the supervisor; the supervisor's side needs `delegate`.
   - Every admission computes the unchanged conjunction: grants ∩ the supervisor's current permissions ∩ delegation authority ∩ platform policy.
   - The manifest is checked at apply, and refused with the pool and grant that fail. It is checked again at every run and every tool call.
   - There are no relations. "Only pool X may do Y" means "only pool X is granted Y".
4. **Compilation.** Each member gets one ADR-029 supervisor-owned trigger per manifest trigger. The template is `run`, with `agent_id` set to the member. Event triggers compile to ADR-035 triggers whose source is the kernel's own event journal (decision 7).
   - Templates are complete requests, so they are covered by the existing definition digest, slot identity and idempotency context.
   - **One run per member at a time.** A slot or event that arrives while the member's previous run is unfinished is coalesced: it is recorded and not admitted.
5. **Applying a change.** `PUT` stores the spec and increments `generation`. A DBOS reconciler, keyed by (group, generation), converges and then sets `observedGeneration`.
   - **Running work keeps its bound request.** Narrowing a grant applies at once, because grants are live.
   - **Scale-down and pool removal drain**, highest ordinal first. A draining member gets no new slots, claims or pool-addressed mail.
   - Its current run may finish until `drain_timeout_seconds`. After that it is cancelled through the normal path, and uncertain effects stay `outcome_unknown`.
   - Then its claims are released (decision 2.4), its undelivered instance mail is re-addressed to its pool (or, if the pool is gone, dead-lettered to the supervisor), its triggers are removed and its principal is disabled.
   - A rename is a removal plus an addition. An invalid generation changes nothing.
   - Deleting a group drains every member.

### 2. Collections, records and claims (P2)

```yaml
apiVersion: cardea/v1alpha1
kind: Collection
metadata: {name: items, namespace: ns-a}
spec:
  supervisor: sup-1
  schema: {type: object, properties: {title: {type: string}}, required: [title]}  # JSON Schema 2020-12
  max_record_bytes: 16384
  claims: {lease_seconds: 14400, max_per_holder: 1, max_followups: 6, standalone: false}
  states: [...]           # optional; decision 3
  transitions: [...]
```

1. **Collections** are supervisor-managed with `PUT /v0.2/collections/{name}`, under the same `groups.manage` right, `generation` and dry-run rules. A collection belongs to one namespace and one supervisor.
   - **It is its own document, not part of a group.** Several groups under that supervisor may share it.
   - A group lists the collections it uses in `spec.collections`. Apply checks that each one exists in the namespace and has the same supervisor.
   - Removing a collection that a group still references is refused.
2. **Records.** A record holds:
   - `record_id` and `data`, validated against the schema;
   - `labels` (at most 16) and `links` (at most 32, each `{rel, url, external_id, observed_state, observed_at}` with free-form `rel`);
   - `state`, null when the collection has no state machine;
   - `holder`, `claim_epoch` and `lease_expires_at`;
   - `version`, `created_by` and timestamps.

   `record_events` is append-only and stores actor, task, receipt, old and new values. It is the record's history.
   - **Updates are compare-and-set.** Every write carries `expected_version` and is refused with `version_conflict` if the version has moved. This is the same semantics as `objects.write`.
3. **Built-in operations.** They are in-process installed operations, served on the per-attempt MCP endpoint and receipted through the invocation core (ADR-023/026). Each needs a resource-qualified grant `record:<collection>/<action>`, written in the same form as ADR-033's `harness:<id>`.

   | Operation | Effect | Grant |
   |---|---|---|
   | `records.create` | creates a record in the collection's initial state; ADR-026 scope on `/collection` and `/client_key` (the collection is part of the scope so one key cannot dedupe across collections) | `record:C/create` |
   | `records.get`, `records.query` (filter by state, label, holder, field equality; paged) | read | `record:C/read` |
   | `records.update` (data, labels, links; compare-and-set) | effect | `record:C/update` |
   | `records.transition` (decision 3) | effect | `record:C/<transition>` |
   | `records.claim`, `records.release` (only when `standalone: true`) | effect | `record:C/claim` |
   | `records.claimed` | read: the caller's claims | `record:C/read` |

   The operation names themselves are not grants. A run lists `records.*` in `operations`, and its record grants authorize each call, checked under the live ceiling inside the transaction that reads or writes the record (implemented in slice 1).

   A collection may add a CEL **write guard** per action, over `record`, `args` and `caller` (`id`, `group`, `pool`). One example is a per-record check that a member may update only records it holds: `record.holder == caller.id`. The guard can only narrow what the grant allows.
   - **CEL limits.** Guards use the same CEL evaluator and the same static limits as ADR-036 slice 1:
     - no comprehension macros;
     - at most 512 characters;
     - a fixed function list;
     - compiled and checked when the collection is applied.
   - **Fail closed.** A guard that is false, or that errors at evaluation, refuses the call or transition.
4. **Claims.** A claim sets `holder` to the calling principal.
   - It is atomic. One `BEGIN IMMEDIATE` transaction re-reads the record, checks it is unclaimed, the guard and the holder's limit, then sets the holder, increments `claim_epoch`, sets the lease and appends the event. SQLite's single writer means exactly one of several concurrent claims succeeds. The others get `record_claimed` (409).
   - **It belongs to a principal, not to a run,** so it survives across runs.
   - **Renewal requires evidence the holder is alive.** At each attempt start of a holder's run, the lease becomes at least the attempt deadline plus 120 s. *Amended 2026-11-17:* only if the holder's previous attempt on the claim did not fail; see [Amendment (2026-11-17): only progress renews a claim](#amendment-2026-11-17-only-progress-renews-a-claim). When a holder's run succeeds, the lease becomes now plus the full lease. An idempotent re-claim also renews. Failed or crashed runs renew nothing.
   - **Fencing.** A holder's runs see `(record_id, claim_epoch)` in `records.claimed`. Holder-only operations check the epoch, and a stale holder is refused with `claim_lost`. Effects taken for a record should use `idempotency_context = <record_id>.<epoch>` (ADR-026; record IDs are unique across collections, and the lead chose this form on 2026-11-09 so the context is always a valid identifier). `records.claim` and `records.claimed` return it. Fencing stops at Cardea's invocation boundary.
   - **Follow-up wake for idle holders.** A holder only runs on its triggers. The ADR-024 tick therefore admits one coalesced follow-up run when two conditions hold: less than half the lease is left, and the holder has no queued or running run.
     - The follow-up uses the holder's first trigger template, with request ID `<holder>.claim.<record_id>.<epoch>.<n>`, and pays from its budgets.
     - At most `max_followups` follow-ups are admitted per epoch unless the holder records a new event on the record. After that the claim lapses, and the supervisor gets a mailbox message. *Slice 2:* the message is kernel mail from the runtime to the collection's supervisor, committed with the expiry, next to the journal event `record.claim_expired` with `reason: followups_exhausted`.
     - **Apply-time check:** `lease_seconds ≥ 2 × attempts × timeout_seconds + 240` for every pool granted `claim` on the collection. A manifest that fails it is refused with `claim_lease_too_short`.
   - **Expiry.** The tick releases expired claims: holder cleared, epoch incremented, a `claim_expired` event, and the state set to the acquiring transition's `on_claim_expiry` target (decision 3). A holder that stops renewing loses the record at most one lease plus one tick after its last renewal.
5. **External trackers are mirrors.** GitHub and Gitea lack an atomic claim, so they cannot own records. An operations package may provide three things:
   - **mirror out:** installed effect operations, with an ADR-026 scope on the record, write an external issue per record and store it as a link;
   - **import in:** an ADR-035 trigger runs an agent that calls `records.create`;
   - **observe:** an operation updates a link's `observed_state`.

   Observing never transitions a record by itself (carried decision 3).

### 3. State machines (P3)

A collection may declare a flat state machine. The table is configuration; the kernel only enforces it.

```yaml
states: [s1, s2, s3]
initial: s1
terminal: [s3]
transitions:
  - name: t1                    # grant record:C/t1; the call is records.transition {record_id, transition: t1, args}
    from: [s1]
    to: s2
    guard: "args.x > 0 && record.data.owner != caller.id"   # CEL, optional
    claim: acquire              # acquire | release | holder | none (default none)
    requires_receipt: {operation: pkg.do_thing, in: same_task}   # optional evidence
    approval: {level: always, reason: "...", expires_after_seconds: 86400, on_expiry: resume}   # ADR-036, optional
    on_claim_expiry: s1         # where an expired claim returns the record (with claim: acquire)
```

1. **Semantics.** `records.transition` runs in one transaction. The kernel checks:
   - the caller's live grant `record:C/<transition>`;
   - that `state ∈ from`;
   - the guard, under the CEL limits of decision 2.3. A failing guard (false or an evaluation error) **refuses the transition** with `guard_refused`;
   - the claim rule. `acquire` claims the record as in decision 2.4. `holder` requires the current holder and epoch. `release` requires them and then clears the claim.
   - the evidence, when `requires_receipt` is set: the call must cite a receipt ID of a successful (or reconciled-applied) call of that operation, made by the caller's task, under an idempotency context that names this record. With `result`, the cited call's output must also satisfy a guard ([amendment, 2026-11-16](#amendment-2026-11-16-guards-over-the-cited-receipts-result)).

   It then writes the state and the history row and emits the event. There are no implicit transitions.
2. **Approval gates are ADR-036 rules, not a second mechanism.** A transition's `approval` compiles into an ADR-036 per-grant rule on `records.transition`. Its condition is `args.collection == 'C' && args.transition == 't1'`, combined with the transition's own condition if it has one. The call then follows ADR-036 exactly:
   - the arguments are frozen;
   - it returns `approval_pending`;
   - the wait is durable;
   - an approver holding the `approve` mode on `record:C/t1` decides;
   - the frozen transition is executed once and re-checked against the live ceiling.

   Self-approval is refused by ADR-036's requester exclusion. An approver for `record:C/t1` needs the `approve` mode on that resource-qualified grant. ADR-036 owns approvals, so this is defined there, in [ADR-036, Amendment (2026-11-09): resource-qualified approve](036-approval-waits.md#amendment-2026-11-09-resource-qualified-approve).
3. **Changing the table.** A new collection generation may add states and transitions freely. Removing a state that records still occupy is refused, unless the manifest gives `migrate: {from: old, to: new}`. The reconciler then applies that move as recorded `migrated` events. Records keep their history.
4. **No state machine** means plain records with compare-and-set updates and, if `standalone: true`, standalone claims.

### 4. Mailboxes (P4)

1. **Model.** `mailbox_messages` holds:
   - `message_id` (UUID) and `namespace`;
   - `sender` (principal, task, receipt);
   - `to`, one of `{instance: <principal>}`, `{pool: <group>.<pool>}` (any one member) or `{group: <group>}` (every member);
   - optional `record` (collection and ID);
   - `body`, an A2A 1.0 `Message` `parts` array (text and data parts, at most 16 KiB);
   - `created_at`.

   `mailbox_deliveries` has one row per recipient, with `state` (`pending`, `leased`, `consumed` or `dead`), `task_id`, `attempt` and `deliveries`.
2. **Sending.** Agents send with `mailbox.send` (grant `mail:<address>`, ADR-026 scope on `/client_key`). The supervisor sends with `POST /v0.2/mailbox`. The message and its delivery rows commit in the sender's receipt transaction, so a message exists exactly when its send succeeded.
   - **Least privilege.** An agent may send only to addresses it holds a `mail:<address>` grant for: an instance, a pool or a group, each in the namespace. There is no implicit mail between any two principals of a namespace.
   - A grant for a pool or group address does not cover its individual instances.
3. **Delivery as context.** At attempt start, the built-in context source `mailbox.inbox` leases pending deliveries, oldest first and up to its byte budget. The lease is recorded in the attempt checkpoint transaction, and a pool delivery is bound to the first member that leases it.
   - A retried attempt sees the same deliveries.
   - When the run succeeds they become `consumed`. When it fails or is cancelled they return to `pending`, with `deliveries` incremented.
   - At `max_deliveries` (default 3) a delivery becomes `dead`, and the sender and the supervisor are notified. Redeliveries notify no one (carried decision 6).
4. **Events.** Every send and every delivery-state change appends a kernel journal event with a CloudEvents shape: `cardea.mailbox.sent`, `cardea.mailbox.delivered`, `cardea.mailbox.dead`, with `subject` set to the recipient. Group triggers use them to wake the recipient (decision 6).
5. **Relation to A2A.** A2A remains the wire for delegation to a running agent (ADR-017), with a reply expected. A mailbox is store-and-forward between principals that may not be running. It reuses A2A's message body, so a future adapter could accept A2A `message/send` into a mailbox address. That adapter is not designed here.
6. **Audit.** Messages and deliveries are append-only to agents. The run view lists the messages each run consumed, and `GET /v0.2/mailbox` pages messages with their delivery history.

### 5. Group context and spend (P5)

1. **Built-in context sources** are installed read operations, listed in a run template's `context` like any ADR-031 entry and rendered as ADR-031 blocks with its untrusted-data preface and escaping.

   | Source | Content | Default budget |
   |---|---|---|
   | `records.claimed` | the caller's claims, with full data, epoch and lease | 8 KiB |
   | `mailbox.inbox` | leased deliveries (decision 4.3) | 6 KiB |
   | `runs.recent` | the caller's last N runs: outcome, records touched, trimmed text | 4 KiB |
   | `records.summary` | per collection: counts by state, and records in states the caller may transition from, titles only | 3 KiB |
   | `records.query` | any query, for example the latest entries of a decisions collection | 2 KiB |

   Each block carries `as_of` (one read snapshot at attempt start) and the journal cursor. A block over budget drops its oldest entries and says how many with `truncated`. Agents refresh during a run with the same operations as tools.
2. **ADR-031 amendments.**
   - A context entry gains an optional `max_bytes`, and a run gains `context_max_bytes` (default 24 KiB, at most 64 KiB).
   - The entry limit rises from 4 to 8.
   - `mailbox.inbox` is the only context source that writes. It writes only kernel bookkeeping, the delivery lease, and the run's terminal transition settles that lease. A failed fetch therefore still has nothing external to reconcile.
3. **Spend.** Group and pool `spend` are ADR-015-style reservation accounts per window.
   - Admission reserves `max_cost_usd` against both, and refuses with `budget_exhausted` when either would be exceeded.
   - Settlement replaces the reservation with the reported or metered cost (ADR-033). Unknown cost keeps the full reservation.
   - This is a metered bound, not a provider invoice.
4. **Expectations.** Per-run expectations are ADR-029's `expect`, unchanged. Windowed `expect_window` entries count receipted operations, or `records.transition` calls with a named transition, across a pool over a day or week. At window close they send `expectation_unmet` or `expectation_exceeded` mail to the supervisor. They never fail a run after the fact.

### 6. Kernel events as trigger sources

Record transitions (`cardea.record.transitioned`, `subject` = `<collection>/<record_id>`, data `{from, to, transition}`), claim expiry and the mailbox events are appended to the kernel journal in the same transaction as the change. A group trigger with `event:` compiles to an ADR-035 trigger whose source is the kernel journal (`source = cardea://<namespace>`) instead of an HTTP sender. No signature is needed, because the kernel is the producer. It uses the same matching, the same dedupe on (trigger, source, id), the same admission, and the same `trigger_event` data block. This is a small extension of ADR-035: an internal source beside the HTTP endpoint. **The source is namespace-local.** A trigger matches only journal events of its own namespace, and cross-namespace triggering is a revisit item.

## Integration

- **Authority.** New rights: `groups.manage`, and the resource-qualified grants `record:<collection>/<action>` and `mail:<address>`. There is one new provisioning power: the runtime-bound principals described in decision 1.2. The live-ceiling formula is unchanged, and a group member's run is an ordinary root agent run of its supervisor.
- **State.** One Alembic migration after the current head (`m6_004`) adds these tables:
  - `agent_groups` and `group_members`;
  - `collections`, `records` and `record_events`;
  - `mailbox_messages` and `mailbox_deliveries`;
  - `spend_accounts`.

  Triggers gain `managed_by = group`.

  *Slice 1 (2026-11-09):* because groups and mailboxes are built in parallel, each slice adds its own migration. Migration `m10_records` adds `collections`, `records` and `record_events`, including the claim columns (`holder`, `claim_epoch`, `lease_expires_at`, `followups`), the `state` column and the claim, transition and migration event kinds, so slices 2 and 3 need no further change to these tables.
- **Compatibility.** Without groups or collections nothing changes. ADR-031's amendments are additive.
- **Operational cost.** No new service or scheduler. Each apply runs one DBOS workflow. The per-minute tick gains a sweep over claims and windows.
- **Dependencies.** None new: `common-expression-language` 0.10.0 is already pinned by ADR-036 slice 1.

## Worked examples (configuration only)

Both examples use only the primitives above plus an operations package. Names are illustrative.

### A. Software team

The operations package provides the installed operations `vcs.open_change`, `vcs.read_change`, `vcs.comment` and `ci.status`.

```yaml
kind: Collection
metadata: {name: work, namespace: eng}
spec:
  schema: {type: object, properties: {title: {type: string}, body: {type: string}, assignee_pool: {type: string}}, required: [title]}
  claims: {lease_seconds: 14400, max_per_holder: 1, max_followups: 6}
  states: [open, ready, in_progress, in_review, done, cancelled]
  initial: open
  terminal: [done, cancelled]
  transitions:
    - {name: triage,   from: [open], to: ready, guard: "args.assignee_pool == 'eng-team.dev'"}   # "assigns to developers"
    - {name: start,    from: [ready], to: in_progress, claim: acquire, on_claim_expiry: ready,
       guard: "caller.pool == record.data.assignee_pool"}
    - {name: submit,   from: [in_progress], to: in_review, claim: holder,
       requires_receipt: {operation: vcs.open_change, in: same_task}}
    - {name: request_changes, from: [in_review], to: in_progress, guard: "caller.id != record.holder"}
    - {name: approve,  from: [in_review], to: done, claim: release, guard: "caller.id != record.holder"}
    - {name: cancel,   from: [open, ready, in_progress, in_review], to: cancelled, claim: release}
---
kind: Collection
metadata: {name: decisions, namespace: eng}      # the decisions log is just another collection
spec: {schema: {type: object, properties: {title: {type: string}, summary: {type: string}}, required: [title, summary]}}
---
kind: AgentGroup
metadata: {name: eng-team, namespace: eng}
spec:
  supervisor: sup-eng
  collections: [work, decisions]
  spend: {usd: 40, window: day}
  pools:
    - name: principal              # reviews architecture and changes, records decisions, can block
      replicas: 1
      grants: [objects.read, objects.write, models.invoke, "record:work/read", "record:work/approve", "record:work/request_changes",
               "record:decisions/create", "record:decisions/read", vcs.read_change, vcs.comment, ...]
      triggers: [{event: {types: [cardea.record.transitioned]}}]   # wakes on submit (and other transitions)
    - name: product                # exercises the system, files work
      replicas: 1
      grants: [objects.read, objects.write, models.invoke, "record:work/create", "record:work/read", ci.status, ...]
      triggers: [{schedule: {cron: "0 10 * * 1-5", timezone: UTC, misfire: skip}}]
    - name: lead                   # prioritises and assigns
      replicas: 1
      grants: [objects.read, objects.write, models.invoke, "record:work/read", "record:work/update", "record:work/triage", "record:work/cancel", "mail:eng-team.dev"]
      triggers: [{schedule: {cron: "0 9 * * 1-5", timezone: UTC, misfire: skip}}]
    - name: dev                    # implements claimed work, opens changes
      replicas: 3
      grants: [objects.read, objects.write, models.invoke, "record:work/read", "record:work/start", "record:work/submit", vcs.open_change, ci.status, "mail:eng-team.lead"]
      run: {context: [{operation: records.claimed}, {operation: mailbox.inbox}, {operation: runs.recent}]}
      triggers: [{schedule: {cron: "0 */2 * * 1-5", timezone: UTC, misfire: skip}},
                 {event: {types: [cardea.mailbox.sent]}}]
```

- **The review gate** is the `approve` and `request_changes` transitions. Only the principal pool is granted them, and the guard stops a holder from approving its own work.
- **"Can block"** means that without `approve`, nothing reaches `done`.
- **"Assigns to developers"** is the `triage` guard plus the `start` guard.
- **A human-approved merge** would be an ADR-036 rule on `vcs.merge`. It needs no record configuration.

### B. Discretionary trading desk

The operations package provides:
- `risk.check`, a read operation that returns exposure against configured limits;
- `broker.place_order`, an effect with an ADR-026 scope on `/order_ref`, a reconciler that looks the order up at the broker, and a refusal (`risk_limit`) when the order would breach limits;
- `broker.fills`, a read operation.

Broker fill notifications arrive as ADR-035 webhooks.

```yaml
kind: Collection
metadata: {name: orders, namespace: desk}
spec:
  schema: {type: object, required: [instrument, side, qty, limit_price, rationale],
           properties: {instrument: {type: string}, side: {enum: [buy, sell]}, qty: {type: number, exclusiveMinimum: 0},
                        limit_price: {type: number}, rationale: {type: string}, broker_order_id: {type: string},
                        filled_qty: {type: number}}}
  claims: {lease_seconds: 3600, max_per_holder: 4, max_followups: 3}
  states: [proposed, approved, placed, filled, reconciled, rejected, expired, cancelled]
  initial: proposed
  terminal: [reconciled, rejected, expired, cancelled]
  transitions:
    - name: approve
      from: [proposed]
      to: approved
      guard: "record.created_by != caller.id"
      approval: {level: conditional, when: "true", reason: "Every order needs a desk approver", expires_after_seconds: 3600,
                 on_expiry: resume, distinct_from_supervisor: false}
    - {name: reject, from: [proposed], to: rejected}
    - {name: place, from: [approved], to: placed, claim: acquire, on_claim_expiry: approved,
       requires_receipt: {operation: broker.place_order, in: same_task}}
    - {name: fill, from: [placed], to: filled, claim: holder}
    - {name: reconcile, from: [filled], to: reconciled, claim: release, requires_receipt: {operation: broker.fills, in: same_task}}
    - {name: expire, from: [proposed, approved], to: expired}
---
kind: AgentGroup
metadata: {name: desk, namespace: desk}
spec:
  supervisor: sup-desk
  collections: [orders]
  spend: {usd: 20, window: day}
  pools:
    - name: analyst                # proposes orders
      replicas: 2
      grants: [objects.read, objects.write, models.invoke, "record:orders/create", "record:orders/read", risk.check, market.quotes]
      triggers: [{schedule: {cron: "*/30 13-20 * * 1-5", timezone: UTC, misfire: skip}}]
    - name: risk                   # submits proposals for approval; may reject
      replicas: 1
      grants: [objects.read, objects.write, models.invoke, "record:orders/read", "record:orders/approve", "record:orders/reject", "record:orders/expire", risk.check]
      triggers: [{event: {types: [cardea.record.transitioned]}}]
    - name: execution              # places approved orders and reconciles fills
      replicas: 1
      grants: [objects.read, objects.write, models.invoke, "record:orders/read", "record:orders/place", "record:orders/fill", "record:orders/reconcile",
               broker.place_order, broker.fills]
      triggers: [{event: {types: [cardea.record.transitioned]}}, {event: {source: "broker", types: [fill]}}]
```

**Order flow.**
1. An analyst creates an order in `proposed`.
2. The risk agent runs `risk.check` and calls `transition approve`. The ADR-036 rule makes that call wait for a human holding `approve` on `record:orders/approve`; the `distinct_from_supervisor` and requester rules apply.
3. Once approved, the transition executes, and the execution agent wakes on the transition event.
4. The execution agent claims the order with `place`. It calls `broker.place_order`, scoped by the order reference, which enforces risk limits and is reconciled if interrupted. It cites that call's receipt in the transition.
5. A fill webhook wakes the execution agent, which transitions the order to `filled`.
6. The execution agent calls `broker.fills` and transitions the order to `reconciled`.

A crash between placing and transitioning leaves the order `approved`. The effect scope deduplicates a retried placement, and an expired claim returns the order to `approved` with a new epoch.

## Acceptance tests (portable tests written; none run on Debian)

1. **Restructure by configuration only.** Apply example A and run one record through `open → … → in_review → in_progress → in_review → done`. Then change only the configuration:
   - set `dev` replicas to 4 and remove `product`;
   - add a state `blocked` with two transitions;
   - remove the state `cancelled`, with `migrate`.

   The dry-run plan lists exactly these changes. In-flight runs keep their requests, the removed pool drains, records migrate, `observedGeneration` converges, and no code changes.
2. **Same primitives, other domain.** Example B passes its flow end to end with fake broker operations. This covers ADR-036 approval (approve, reject and expire), placement deduplicated across a crash, and a fill event through ADR-035. No Cardea change is needed between tests 1 and 2.
3. **No double claim.** Twenty concurrent claims from two members: exactly one wins. Kill the daemon after the claim commits: one holder after restart. Let the lease expire: a new epoch, `claim_lost` for the old holder, and the new holder proceeds.
4. **Idle holder keeps its claim; a failed holder loses it.** Use a weekly schedule and a 1 h lease.
   - An idle, healthy holder keeps its claim, with the same epoch, through follow-up wakes.
   - A holder whose runs all fail loses the claim within lease + 60 s. *Amended 2026-11-17:* within the bound stated in the [amendment](#amendment-2026-11-17-only-progress-renews-a-claim), and never extended by an attempt that follows a failed one.
   - A holder that never touches the record stops getting follow-ups after `max_followups` follow-ups, and the claim lapses.
   - A lease below the apply-time bound is refused.
5. **Message once, across restart.** Send a message, then kill the daemon before delivery. The next run receives it. That run fails, and the following run receives it again (`deliveries = 2`) and succeeds. No later run sees it. A pool message is consumed by exactly one member, a group message by every member. After the third failed delivery the message is dead-lettered and the sender is notified.
6. **Ceiling.** Revoke one grant from the supervisor: the next run of each pool that uses it is refused, and a running one stops at its next call. A manifest granting something the supervisor cannot delegate is refused.
7. **Guards and evidence.** A guard error refuses the transition. `submit` without a cited receipt is refused. A receipt from another task or record is refused.
8. **Budgets.** With a group ceiling equal to two runs' `max_cost_usd`, the third concurrent admission is refused. Unused reservation is released, and unknown cost is kept.
9. **Context bounds.** Every block respects its budget and the total, truncation is declared, and markup in records or mail cannot close a block.
10. **Kernel-event triggers.** A transition wakes the subscribed member exactly once per event across a restart, and bursts are coalesced.

Portable tests go in `apps/api/tests/service/`. Before the record is called verified, tests 3–5 also run on Debian with a real daemon restart.

## Amendment (2026-11-16): team overview

- **Requirement.** A supervisor needs one view of a group's state: who is working on what, what is stuck and what it costs. It must use the rights the supervisor already has and add no team concept to the kernel. Today that view takes many reads: the group, each collection, the mailbox, approvals, runs and the journal. Those reads are taken at different moments, so their numbers can disagree.
- **Candidates.**

  | Candidate | Fit |
  |---|---|
  | Kubernetes-style `status` on the group (`kubectl describe`) | The group already has `status.members` (decision 1). Folding claims, mail, approvals and spend into it would make every `GET` heavy, and would mix observed state with the spec's status. The shape is reused: a status-like, read-only document. |
  | A metrics stack (Prometheus and Grafana) | Good for time series, but it needs a second service, and it cannot apply Cardea's live authority to a record or a message. Revisit for history and alerting. |
  | Separate reads that the client joins | Already possible. It cannot give one snapshot, and every client would re-implement the join. |
- **Decision.** Add one read-only `GET /v0.2/groups/{name}/overview?namespace=`.
  - **Who may read it.** Exactly who may read the group (`GET /v0.2/groups/{name}`): its supervisor, holding `groups.manage` in the namespace. There is no new grant, and anyone else gets the same `404 group_not_found`.
  - **One snapshot.** Every section is read in one SQLite read transaction, so the counts agree with each other. The response carries `as_of` and the journal `cursor` of that snapshot.
  - **Sections.** It aggregates only what the earlier slices store:
    - each pool's members: state, active run, claims held, and last run outcome;
    - for each listed collection: counts by state, and the claimed records with holder, epoch and age;
    - mailbox counts by address and delivery state (pending, in flight, dead);
    - open approval requests of the group's runs;
    - each spend account's current window (used against ceiling), and the last closed `expect_window` results;
    - the latest journal events produced by members or their runs, limited to the domain events that journal triggers see (mail, record and approval events).
  - **Bounds.** Every list is bounded and says how many entries it left out (`truncated`).
  - **No new storage.** It needs no migration, no index and no new state.
- **No page.** The kernel serves no static pages, and adding a web UI is out of scope. The walkthrough (`make teams`) prints the software team's overview at the end of its run.

## Amendment (2026-11-21): team status API

- **Requirement.** A supervisor, or a tool acting as one, needs the team's state as JSON in answerable pieces: work by state and holder, active and recent runs with cost and outcome, mail between roles, pull requests with review state, spend against every ceiling, and what is paused or waived. The overview (above) is one bounded snapshot for people; it cannot be paged, and it has no runs, pull requests or host allocation. No write path, and no one but the supervisor.
- **Candidates.**

  | Candidate | Fit |
  |---|---|
  | The overview, extended | One snapshot must stay small; runs, mail and pull requests grow without bound, so it would need paging in every section and would break its fixed shape. Rejected for these sections; the overview stays as it is. |
  | The existing reads (`GET /v0.2/mailbox`, the run view, `GET /v0.2/groups/{name}`) | They answer for one message or one task, and mail needs the caller to be a sender or recipient. They give no group-wide list, no counts and no ceilings. They stay the detail reads. |
  | A metrics stack (Prometheus) or the host's own pull-request pages | Separate services; neither applies the supervisor's live authority, and pull requests there are the host's view, not what the kernel's receipts record. Revisit for history. |
  | Paged JSON resource lists (the repository's own convention: `after` cursor, `limit`, `next`) | Fits. Reused. |
- **Decision.** Add six read-only routes, `GET /v0.2/groups/{name}/status/{work,runs,mail,changes,spend,standing}?namespace=`, in `service/team_status.py`.
  - **Who may read.** Exactly who may read the overview: the group's live supervisor holding `groups.manage`. No credential is `401`; anyone else is `404 group_not_found`. A supervisor disabled by the kill switch has no live authority, so it is refused with `principal_disabled`, as for every route.
  - **Read-only.** Only `GET` is routed (other methods answer `405`); no table is written and none is added.
  - **Bounds.** List sections take `limit` (1 to 100, default 25) and an opaque `after`, and return `next`. Counts (`by_state`, `by_holder`, `totals`) cover the whole group. The holder summary and a pull request's review list are capped. Titles are clipped to 200 characters; message bodies, record data and run output are not returned.
  - **Sections.**
    - `work`: records of the group's collections by state, live claims by holder, and a page of records (filters `collection`, `state`, `holder`).
    - `runs`: the members' runs newest first, each with state, outcome (the terminal state, null while active), failure code, reported cost (null while unknown) and its spend reservation; filter `active`.
    - `mail`: messages sent from or to the group's roles, with role (pool, `supervisor`, or none), delivery counts by state and size; no bodies.
    - `changes`: pull requests from the kernel's own `vcs.open_change`, `vcs.review` and `vcs.merge` receipts: open or merged, the newest deciding review (`APPROVED` or `CHANGES_REQUESTED`, else `none`) and the latest reviews. The kernel does not ask the host, so a pull request closed on the host without a merge still shows open.
    - `spend`: each account's usd and run ceiling against use, remaining and `at_ceiling` (group, then pools), and the supervisor's host allocation (tool time, output bytes, concurrency).
    - `standing`: the group's state, disabled and draining members, `paused` (not active, or every active member disabled), and the registry's host-rule waivers (ADR-037 amendment 2026-11-21) for repositories the supervisor holds a `repo:` grant for. A waiver on another repository is not disclosed.
  - **Consistency.** Each section is one read transaction. Sections are separate requests, so they are not one snapshot; use the overview when one is needed.
- **Verification.** `tests/service/test_team_status.py` covers each section on fixtures, paging and bounds, refusal of unauthenticated, other and disabled callers, and that no other method is routed.

## Amendment (2026-11-16): guards over the cited receipt's result

- **Requirement.** "Accept only after a passing run" must be enforced by the kernel, not left to the reviewer agent ([ADR-038](038-throwaway-test-environments.md), owner decision on question 3). Receipt evidence (decision 3) checks only that a successful call of the named operation exists. A call that ran and reported a failure is still a successful call.
- **Decision.** `requires_receipt` gains an optional `result`: a CEL guard over the cited call's output, bound as `result`.

  ```yaml
  requires_receipt: {operation: env.try, in: same_task, result: "result.passed == true"}
  ```

  - **What it sees.** Only `result`, the output recorded in the cited receipt (or the reconciled output, for a reconciled-applied call). It cannot read the record, the transition's `args` or the caller; those remain the transition's own `guard`.
  - **Limits.** It uses the same evaluator and limits as other guards (ADR-036): size, the allowed functions, and no comprehension macros. An operation whose result such a guard should check reports a summary field, as `env.try` reports `passed`.
  - **It fails closed.** A false value, an evaluation error (a missing field, a type mismatch) or a receipt with no output refuses the transition with `receipt_result_refused`. Nothing changes.
  - **Which receipt.** The same receipt the requirement already selects. With `same_task` and no `receipt_id`, that is the task's latest successful call for the record, so a later failing run cannot be passed over in favour of an earlier passing one.
  - **Checked at apply.** A guard that does not compile, or that names any variable other than `result`, is refused when the collection is applied (`422`).
  - **Compatibility.** The field is optional. A requirement without it is unchanged and keeps the collection's digest and generation, since the stored spec omits the absent field. No migration is needed.
- **Tests** (`apps/api/tests/service/test_state_machines.py`):
  - a failing cited result is refused with `receipt_result_refused`, and a passing one is accepted;
  - a guard that cannot evaluate refuses;
  - guards naming `record` or `args`, using a comprehension macro, or empty, are refused at apply;
  - a requirement without `result` keeps its digest.

## Amendment (2026-11-17): run ceilings, refused-trigger notices and record event attributes

These came from deploying a dev team on a real host (`deploy/team-kit`, [runbook](../runbooks/dev-team.md)). That team shares the owner's model subscription, so it needs a bound that does not depend on reported cost, and a supervisor who hears when that bound stops the team.

- **Run ceilings.** A spend account (decision 5.3) may hold `runs`, admitted runs per day or week, with or without `usd`. Admission counts the window's reservations and refuses the next run past the ceiling with `budget_exhausted`, exactly as for dollars. A retry or approval continuation of an admitted run is not a new run. An account without `runs` keeps its stored form and digest. The overview reports `runs` and `used_runs`.
- **A refused trigger mails the supervisor.** When a schedule or journal trigger's admission is refused by a ceiling, the kernel mails the group's supervisor once per pool and window. The client key names the windows, so later refusals add nothing. The notice carries `code: budget_exhausted`, the pool and the windows. Runs resume when the window turns, on the trigger's next slot or event. Together with the existing stop before a retry, this makes a ceiling a hard stop until the next day.
- **Record event attributes.** Record journal events now carry two CloudEvents extension attributes: `recordstate`, the record's state after the change, and `transition`, the transition that made it. A trigger can then wake only on, for example, `{"exact": {"recordstate": "in_review"}}` instead of on every change.
- **Tests:**
  - `test_group_spend.py`: run ceilings for the group and for pools, `usd` and `runs` together, the validation, and one notice per window from refused schedule slots.
  - `test_journal_triggers.py`: the attributes, and a filter on them.
  - `test_team_kit.py`: the kit end to end on a kernel. An assignment wakes both developers and only one claims the item; the kill switch refuses new runs; the PM stops at its role's run ceiling; the status summary.

## Amendment (2026-11-17): only progress renews a claim

Decided by the lead after a Debian acceptance finding (`experiments/debian-acceptance/groups.py`, test 4); the owner may veto.

- **Finding.** On a 300 s lease, a holder whose runs all failed kept its claim for 410–436 s. Each failing follow-up's attempt start called `claims.renew_for_attempt`, which extended the claim to the attempt deadline plus 120 s. Repeated failures therefore kept a dead holder's claim alive until its follow-ups ran out, against decision 2.4's intent ("Failed or crashed runs renew nothing").
- **Rule.** Only work that is making progress keeps a claim.
  - An attempt start extends the holder's claims only if the holder's previous attempt on that claim did not fail.
  - After a failed or crashed attempt, the next attempt may still run, but the claim is not extended. It lapses at its current expiry, and that attempt's writes to the record are then fenced as usual (`claim_lost`).
  - Progress is a successful run (which renews to the full lease, as before), a successful session that parks for an approval, or a successful claim call (`records.claim`, an idempotent re-claim, or a holder transition). Each lets the next attempt start renew again.
  - The heartbeat that renews a long confined call's own lease (ADR-023 amendment) is unchanged. It extends the task's lease, never a claim.
- **Bound.** Let *P* be the holder's last progress on the claim and *E* the claim's expiry right after it (*P* plus the full lease after a successful run). If the holder's attempts all fail from then on, the claim is released by the sweep no later than max(*E*, *S* + *A* + 120 s) + 60 s.
  - *S* is the start of the first attempt after *P* (which must start before *E*, while the claim is live).
  - *A* is that attempt's lease: its `attempt_timeout_seconds` plus the 30 s settle margin.
  - The 60 s is one minute tick for the sweep.
  - So, on any lease: **within lease + one attempt's lease + 120 s + 60 s of the last progress, and never extended by an attempt that follows a failed one.**
- **State.** Migration `m19_claim_attempt_renewal` adds `records.attempt_renewal` (1 by default, so existing claims behave as before until their next attempt). An attempt start sets it to 0; progress sets it to 1.
- **What depends on it.** Nothing outside claim upkeep reads the renewal path:
  - receipts record `lease_expires_at` only as an output of the claim calls themselves;
  - `records.claimed` and the overview report the current expiry, which is now simply earlier for a failing holder;
  - follow-up wakes still key on half the lease left and an idle holder.

  A failing holder's claim can now lapse with `reason: lease_expired` before its follow-ups run out, where it used to end with `followups_exhausted`. Both reasons already existed, and the escalation mail is unchanged.
- **Tests.** In `apps/api/tests/service/test_claims.py`:
  - an attempt after a failed one does not extend the claim, and each kind of progress restores the renewal;
  - on the scheduler's clock, a group member's two failing follow-up runs (two attempts each) extend the claim only once and stay within the bound, and the sweep releases the claim within one tick of its expiry.

  The Debian check is `groups.py` test 4, which now measures the failing holder against this bound. It has not run.

## Implementation plan (PR-sized slices, dependency order)

1. **Collections and records:** the migration, the `Collection` model, `PUT/GET` of collections, `records.create/get/query/update` with compare-and-set, write guards and history.
   - Guard evaluation reuses the CEL compilation in `cardea.service.approvals` (ADR-036 slice 1, merged in PR #32). Guards add only their own variables (`record`, `args`, `caller`). There is no second copy of the evaluator or its limits.
2. **Claims:** standalone claim and release, epoch fencing at the tool endpoint, renewal, the expiry sweep, follow-up wakes and the apply-time lease check. Tests 3, 4.
3. **State machines:** `records.transition`, guards, claim effects, `requires_receipt`, and generations with `migrate`. Test 7.
4. **Agent groups:** `AgentGroup` apply and plan, `groups.manage`, member principals, delegated grants, compiled time triggers, one run per member. Test 6.
5. **Mailboxes:** `mailbox.send`, deliveries, `mailbox.inbox` leasing and settlement, dead letters, and the API. Test 5.
6. **Context sources and the ADR-031 amendments:** `records.claimed`, `records.summary`, `runs.recent`, `mailbox.inbox` blocks, and byte budgets. Test 9.
7. **Kernel events as ADR-035 sources:** the journal source, group event triggers and coalescing. Test 10.
8. **Change application:** drain, re-addressing, `observedGeneration`, deletion. Test 1.
9. **Spend accounts and windowed expectations.** Test 8.
10. **Approval-gated transitions** (after ADR-036 slices 2–4 and its 2026-11-09 amendment): transition `approval` compiled to ADR-036 rules. Test 2.
11. **Reference operations packages and examples:** fake `vcs.*` and `broker.*` operations for the tests, and both examples as getting-started material.

## Implementation status

### Slice 4: agent groups (implemented 2026-11-09, portable tests only)

- **Migration `m8_groups`** (`down_revision = "m6_004"`): `agent_groups` (primary key `(namespace, name)`, `generation`, `observed_generation`, spec and digest) and `group_members` (one row per member principal, state `active`, `draining` or `removed`); both refuse deletes. `triggers.managed_by` gains `group`. `trigger_events` gains the kind `coalesced`, which carries the slot and the unfinished run that absorbed it. An index `task_bindings(agent_id)` serves the one-run-per-member check. Only the group tables are added here; collections, records, mailboxes and spend accounts come with their slices.
- **Manifest.** `AgentGroup` (`apiVersion: cardea/v1alpha1`, `kind`, `metadata {name, namespace}`, `spec`, `status`) is validated by Pydantic and sent as JSON. Server-owned fields (`metadata.generation`, timestamps, `status`, `schema_version`) are accepted and ignored, so a `GET` body applies again unchanged. A pool's `run` is the ADR-027 request without its per-slot fields: `objective` (defaulted), `instructions`, `operations`, `context`, `harness`, `model`, `expect` and `bounds {max_turns, max_tool_calls, max_cost_usd, attempts, timeout_seconds (per attempt), run_timeout_seconds}`. Bounds: 16 pools, 32 replicas per pool, 64 members, 8 triggers per pool.
- **API.** `PUT /v0.2/groups/{name}[?dry_run=true]` returns `GroupApplied {dry_run, change (created|updated|unchanged), generation, plan {members_added, triggers_installed, triggers_updated, triggers_removed}, group}`. `GET /v0.2/groups/{name}?namespace=` returns `GroupView` with `status {observedGeneration, members[{principal_id, pool, ordinal, state, disabled, active_task_id, triggers}]}`. `DELETE /v0.2/groups/{name}?namespace=` drains the group and then deletes it (slice 8; slice 4 refused it with 409 `group_drain_unsupported`).
- **Authority.** The caller must be `spec.supervisor` and hold `groups.manage` in the namespace, and platform policy must allow it there. `groups.manage` creates only principals `<group>.<pool>.<n>`: kind `agent`, bound to the kernel's runtime, with no external identity. An existing principal of that name that is not this group's member is refused (`principal_conflict`). Every pool grant is checked against the platform and the supervisor's `allow` and `delegate` modes; a failure names the pool and grant (`group_grant_denied`). Each compiled request then passes the same admission checks as a submitted run. Every slot re-runs full admission, and every tool call re-checks the ceiling, so revoking a grant or disabling the supervisor stops the members. A member's runs are admitted only for its group's supervisor in its namespace (`member_binding`).
- **Compilation.** Each member gets one ADR-029 trigger `<member>.t<i>` per manifest time trigger, `managed_by = 'group'`, so `DELETE /v0.2/triggers` and provisioning cannot change it. A trigger dropped from the manifest is removed; in-flight runs keep their request.
- **One run per member.** Admission refuses a member that has an unfinished run with 409 `member_busy`. The scheduler records such a slot as `coalesced` against that run and closes the slot. A manual submission gets the 409.
- **Reconciler.** Create, update and scale-up converge inside the apply transaction, so `observedGeneration` equals `generation` when it commits. A dry run executes the same transaction and rolls it back, so its plan and refusals are those of the real apply. Scale-down, pool removal and deletion drain members since slice 8 (see below); slice 4 refused them with 409 `group_drain_unsupported`, which slice 8 also replaced with the DBOS reconciler keyed by (group, generation).
- **Formerly refused** (422, never silently ignored, because each was a bound the kernel did not yet enforce): slice 4 refused `spend` and `expect_window`, accepted since slice 9, and `event` triggers, accepted since slice 7. Group event triggers compile to kernel-journal sources (decision 6), so ADR-035's rule that HTTP event triggers are host-owned does not apply to them (see slice 7).
- **Explicit run grants.** A pool's `grants` are the run's complete grants; nothing is added. An ADR-027 agent run needs `objects.read`, `objects.write` and `models.invoke`, a grant for every exposed and context operation, and `harness:<id>` for a non-implicit harness. The worked examples above list the first three.
- **Collection check** (added with slice 1). Apply refuses a `spec.collections` entry that does not exist in the namespace under the group's supervisor, with `422 collection_not_found`. Since slice 8, deleting a collection that a group still lists is refused with `409 collection_in_use`.
- **Decisions in review (lead, 2026-11-09; the owner may veto).**
  1. Member IDs stay `<group>.<pool>.<n>`. Principal IDs are global, so a group name already used in another namespace is refused with `principal_conflict`. Namespacing member IDs is a revisit item.
  2. No grants are added automatically; explicit grants are least privilege (see above).
  3. Every member admission also requires the group supervisor's live `groups.manage`, and platform policy's, in the namespace. Revoking it stops the members at their next slot.
  4. The migration name `m8_groups` stands. Whichever concurrent migration merges second re-points its `down_revision`.
- **Tests** (`apps/api/tests/service/test_groups.py`): apply creates principals, members and triggers; dry run changes nothing and refuses what apply refuses; restructure by manifest only (scale a pool up, add a pool, change the model, drop a trigger); scale-down, pool removal and deletion refused; later-slice fields refused; `groups.manage` and supervisor checks; principal conflict; HTTP routes and the `GET`→`PUT` round trip; the ceiling at apply (naming pool and grant) and at every run; a disabled supervisor stops a running member at its next call and refuses its next slot; slot coalescing and re-admission after the run ends; member binding and `member_busy`; append-only history after the migration. Acceptance test 6 is covered for time triggers. Not run on Debian.

### Slice 5: mailboxes (implemented 2026-11-09, portable tests only)

- **State.** Migration `m11_mailboxes` (`down_revision = "m10_records"`) adds `mailbox_messages`, `mailbox_deliveries` and `mailbox_delivery_events`. The third table is the append-only delivery history (`created`, `leased`, `consumed`, `released`, `dead`, with task and attempt). Messages and history rows cannot be updated or deleted, and a consumed or dead delivery is final. A pool delivery row has `pool` set and `recipient_id` null until a member leases it, so pool and group fan-out need no schema change.
- **Built-in operations.** `mailbox.send` (effect, ADR-026 scope on `/client_key`, kernel reconciler) and `mailbox.inbox` (read) are always in the operation registry. The `mailbox.` prefix is reserved: a host-owner descriptor cannot use it. Both run inside the transaction that settles their receipt, behind a savepoint, so a refusal leaves nothing behind. A crash between intent and settlement leaves the send `outcome_unknown`; the reconciler then finds no message, because none can exist without the receipt, and settles it as `effect_not_applied`. Built-ins are refused as operation tasks (`builtin_operation`).
- **Authority.** A run needs `mailbox.send` and `mail:<address>` in its grants, and the live ceiling is checked for the address at every call. `POST /v0.2/mailbox` needs `mail:<address>` allowed for the caller and the platform in the namespace. An instance recipient must be an enabled agent principal of this kernel's runtime. A pool address `<group>.<pool>` needs at least one active member and creates one unbound delivery. An active member that leases it holds it; a release (failure or cancellation) unbinds it, so any active member can take it next, and its `deliveries` count keeps accumulating across members toward `max_deliveries`. A group address creates one delivery per active member. A grant for a pool or a group does not cover its instances. Addresses are unambiguous: group apply refuses (`principal_conflict`) a `<group>` or `<group>.<pool>` equal to an existing principal ID, and provisioning refuses a new principal ID equal to a group or pool address.
- **Body.** One to 16 A2A 1.0 parts, each checked with the pinned SDK's `Part` message and limited to `text` or `data` (with optional `mediaType` and `metadata`). The canonical body is at most 16 KiB (`body_too_large`, 413).
- **Delivery.** A run whose `context` lists `mailbox.inbox` leases its pending deliveries in its attempt-checkpoint transaction, oldest first, within the entry's `max_bytes` argument (default 6 KiB). The checkpoint records `as_of`, the journal cursor and how many deliveries stayed pending. A retried attempt keeps the same leases and may add more. Mail is delivered in order: a later, smaller message does not overtake one that does not fit. When nothing else is held, the oldest delivery is always leased, so one message larger than the budget cannot block the mailbox; its text is shortened and marked `body_truncated`. The block's `truncated` field counts the deliveries left pending.
- **Settlement.** The run's terminal transition settles its leases: `consumed` on success, back to `pending` on failure or cancellation. `deliveries` counts the runs a delivery was leased to, so the third failed run with the default `max_deliveries = 3` makes it `dead`. A sweep at each lease and on the 30 s maintenance tick settles leases of tasks that ended on any other path.
- **Dead letters.** A dead delivery sends a `notice` from the kernel's runtime principal to the sender and the supervisor, once each. People read notices with the API. A dead notice notifies no one.
- **Events.** Kernel journal events in CloudEvents shape, with `source = cardea://<namespace>` and `subject` = the recipient: `cardea.mailbox.sent` (one per delivery row, at send), `cardea.mailbox.delivered` (when a successful run consumes it) and `cardea.mailbox.dead`. Leases and releases go only to the delivery history, so they cannot wake a recipient.
- **API.** `POST /v0.2/mailbox` (idempotent on `client_key` per sender; a different body under the same key is `request_conflict`), `GET /v0.2/mailbox?namespace=` (paged, oldest first) and `GET /v0.2/mailbox/{message_id}`, each message with its deliveries and their history. The caller sees messages it sent, supervises or receives. The run view lists `messages_consumed`.
- **Decisions in review (lead, 2026-11-09; the owner may veto).**
  1. The built-in is `mailbox.send`; `mail.send` stays free for installed operations.
  2. An oversized message at the head of a mailbox is still leased, shortened and marked `body_truncated`, rather than blocking the mailbox. The full body stays readable with `GET /v0.2/mailbox/{message_id}` by its sender, supervisor and recipient principals.
  3. `cardea.mailbox.delivered` is emitted on consumption only.
  4. Acknowledging notices delivered to human recipients is deferred (revisit item).
  5. `POST /v0.2/mailbox` needs `mail:<address>` for the caller and the platform; no further right.
  6. A released pool delivery is unbound: pool mail is a work queue, so one broken member cannot dead-letter it alone.
  7. Mail addresses must not collide with principal IDs, in either direction.
- **Deferred.** Re-addressing a drained member's mail came with slice 8. The ADR-031 `max_bytes`/`context_max_bytes` amendments are slice 6, and kernel-journal event triggers are slice 7.
- **Tests.** `apps/api/tests/service/test_mailboxes.py` covers part of acceptance test 5: send committed with its receipt; idempotent repeat; refused sends leave nothing; an interrupted send reconciled as not sent; delivery as an untrusted block that markup cannot close; consumed once across a crash and restart; release and redelivery (`delivery = 2`); a dead letter after three failed runs, with notices; grant and size refusals; the inbox budget and truncation; API idempotency and conflict, history, visibility and paging; a pool message consumed by exactly one member, a pool delivery released by a failed member and consumed by another, group and pool addresses refused when they equal a principal and the reverse, a group message by every member, and a pool grant that does not cover its instances. The Debian restart run remains.

### Slice 7: kernel journal events as a trigger source (implemented 2026-11-09, portable tests only)

- **Journal events.** The kernel journal already held the mailbox events (slice 5) and ADR-036's approval events. Record writes now also append `cardea.record.created` and `cardea.record.updated` journal events in the write's transaction. They are CloudEvents-shaped, with `subject = <collection>/<record_id>` and no record data. Claim events are exposed too: `cardea.record.claimed` and `cardea.record.released` come from the same write path, and the claim sweep's `record.claim_expired` appears as `cardea.record.claim_expired`. Transition events follow with slice 3 in the same shape. As event types, approvals appear as `cardea.approval.requested|decided|void|expired|withdrawn` with `subject` = the request ID; their payload carries identifiers and digests only (ADR-036 item 8). Other journal events are not exposed.
- **Journal triggers.** A `TriggerSpec` may carry `journal: {types, filters, subjects, include_own}` instead of a schedule or an ADR-035 `event`. This is the internal source beside the HTTP endpoint.
  - **Source and signature.** The source is always the trigger's own namespace, `cardea://<namespace>`. There is no signature, because the kernel is the sender.
  - **Matching.** ADR-035's matching applies: the exact `type`, `exact`/`prefix`/`suffix` filters on context attributes, and, when given, a `subject` among `subjects`. The attribute `actor` is the principal whose action produced the event: the producer, or the run's agent when the kernel's runtime produced it for a run.
  - **No self-wake.** An event whose actor is the template's own agent is ignored unless `include_own: true`, so a run cannot wake itself, for example through its own sends or consumptions.
  - **Who installs them.** Host provisioning and supervisors (`PUT /v0.2/triggers`, as ADR-029 time triggers) may install journal triggers; HTTP event triggers stay host-owned.
- **State.** Migration `m12_journal_triggers` (`down_revision = "m11_mailboxes"`) does two things:
  - `triggers.kind` gains `journal`.
  - `journal_trigger_cursors` holds one forward-only cursor per journal trigger and a `pending_cursor`. Installation, and re-enabling, start the cursor at the journal's end, so history is never replayed.
- **Admission.** The DBOS minute tick that evaluates time triggers also runs the journal dispatcher, so an event admits its run at most about a minute late. Each matching event goes through `Kernel.admit_scheduled`, the same admission and live ceiling as an ADR-035 delivery.
  - The event reaches the run as `trigger_event`, untrusted data behind ADR-035's preface; data over 4 KiB arrives as a size note.
  - The admitted task, its `trigger_deliveries` row and the cursor move commit in one transaction. The (trigger, source, id) unique index and the request ID `<trigger_id>.e<digest>` dedupe across crashes and restarts.
  - A refusal (for example a revoked ceiling) is recorded with its code, and the cursor moves on, as a refused time slot is closed. There is no sender to retry a journal event.
- **Group event triggers.** A pool's `event` trigger compiles to one journal trigger per member. In `subjects`, `$member`, `$pool` and `$group` stand for the member, its pool address and its group, so `subjects: [$member, $pool]` wakes a member on mail to it or to its pool. `source` may be omitted or must be the group's own journal; any other source is refused with `group_event_source_unsupported`.
- **Coalescing.** One run per member at a time (decision 1.4) also holds for events. An event that arrives while the member's run is unfinished is recorded as refused with code `coalesced`.
  - If that run has not started, it will lease the new mail at its start, so nothing more is owed.
  - If it has started, the event is kept as `pending_cursor`, and one follow-up run is admitted when the member is free. A burst therefore becomes at most one queued run and one follow-up.
- **Claim follow-ups** (`claims.upkeep`) now use the member's first trigger of either kind, so an event-only member keeps its claim through follow-ups.
- **Tests** (`apps/api/tests/service/test_journal_triggers.py`; `test_records.py` for record events; `test_claims.py` for an event-only holder keeping its claim):
  - mail to a member wakes it once and not its peer, and pool mail wakes every subscribed member;
  - a burst coalesces into the unstarted run, and mail coalesced into a started run gets exactly one follow-up;
  - a crash before or after the admission commit never double-admits;
  - a revoked ceiling records `authority_denied` and admits nothing;
  - a member's own pool mail wakes its peer, not itself, and `include_own` opts in;
  - failed runs wake no one;
  - approval events are exposed and large data is bounded;
  - journal triggers are unsigned and namespace-local;
  - group triggers refuse an inbound source.

  Acceptance test 10 is covered portably. Not run on Debian.
- **Decisions in review (lead, 2026-11-09; the owner may veto).**
  1. Waking within about a minute (the DBOS tick) is acceptable for now. An immediate nudge on a mailbox send is a revisit item.
  2. Peers waking each other is by design. The self-wake guard stays self-only.
  3. The 4 KiB cap on event data in a run's context is right.

### Slice 6: context sources and the ADR-031 amendments (implemented 2026-11-16, portable tests only)

- **ADR-031 amendments.**
  - A context entry gains an optional `max_bytes` (256 B to 64 KiB).
  - A run gains `context_max_bytes` (default 24 KiB, 1 KiB to 64 KiB).
  - A run may list up to 8 context entries instead of 4.
  - Group pool run templates accept the same fields.
  - Left at their defaults, the new fields change neither a request's digest nor a compiled group trigger's, so existing triggers and idempotent resubmissions keep their identity.
- **Sources.** All are built-in read operations, receipted as `ctx-NN` like any context call.
  - `records.claimed` (8 KiB by default): the caller's claims.
  - `mailbox.inbox` (6 KiB): the leased mail.
  - `runs.recent` (4 KiB, new): the calling principal's own last finished runs in the namespace, oldest first. Each gives its outcome and failure code, the records it touched (from record history) and the tail of its result text. `limit` is at most 20 and `tail_bytes` at most 2048. The current run and other principals' runs are never listed. It needs the grant `runs.recent`.
  - `records.summary` (3 KiB, new): counts by state (`null` without a state machine) and by label, and up to 50 unclaimed records, titles only, needing `record:<collection>/read`. With a state machine, only records in a state that a transition the caller holds the live grant for may leave are listed as available.
  - `records.query` (2 KiB).
  - Installed read operations share only the total.
- **One snapshot.** The built-in sources of one attempt read through one SQLite read snapshot, taken before the first context call (`Database.snapshot()`).
  - The snapshot is handed explicitly, through `OperationContext.snapshot`, to those sources only: `records.summary`, `records.query`, `records.claimed` and `runs.recent`. They read their authority fresh and their data from the snapshot. The inbox shows the mail leased in the checkpoint transaction.
  - Nothing else reads through it. Admission, policy, cancellation and lease polls, and installed operations all keep fresh reads.
  - It is usable only on the thread that opened it and only while it is open; elsewhere a source falls back to a fresh read.
  - Each of their blocks carries `as_of` and the journal `cursor` of that snapshot as tag attributes: `<context operation="…" status="ok" as_of="…" cursor="N">`. A record committed while the context is being fetched appears in none of them.
- **Fitting.** Blocks are filled in priority order: `mailbox.inbox`, then `records.claimed`, then the rest in request order. The prompt lists them in that order. Each block gets the smaller of its own budget and what is left of the total.
  - A list source drops its oldest entries and reports how many in `truncated`.
  - Any other output that does not fit becomes `{"omitted": true, "bytes", "max_bytes"}`.
  - The inbox is shown whole, because its run consumes exactly what it leased. Its lease budget is the smaller of its entry budget and the run total.
  - Claims are never dropped entirely: at worst `{"claims": [], "truncated": N}`.
  - A source the caller may not read gives ADR-031's `unavailable` block, so a block shows only what the caller's live grants allow.
- **Tests** (`apps/api/tests/service/test_context_sources.py`):
  - list truncation and its count;
  - every block within its budget and the total;
  - inbox and claims first and never dropped;
  - unavailable blocks kept;
  - eight entries, the total bound, and digests unchanged at defaults;
  - one shared snapshot across `records.summary` and `records.query`, with a write during the fetch visible in neither;
  - sources refused without the read grant;
  - `runs.recent` scoped to the caller, excluding the current run and another agent's run, with tail and touched records;
  - `runs.recent` needs its grant;
  - priority order in the prompt;
  - the snapshot is explicit and bound to its thread: ordinary reads stay fresh while it is open, and another thread or a closed snapshot gets no connection (`test_context_sources.py`);
  - a cancel issued during an in-flight context call is seen (`test_agent_runs.py`);
  - `records.summary`'s `available` follows the caller's live transition grants (`test_state_machines.py`).

- **Decisions in review (lead, 2026-11-16; the owner may veto).**
  1. `runs.recent` keeps its explicit `runs.recent` grant: least privilege, consistent with the other sources.
  2. An installed operation's output over budget is replaced by a size note, not cut in the middle. A cut would produce broken JSON and could split a structure the agent relies on.

  Acceptance test 9 is covered portably. Not run on Debian.

### Slice 8: draining and deletion (implemented 2026-11-16, portable tests only)

- **State.** Migration `m14_group_drain` (`down_revision = "m13_state_machines"`) adds `group_members.drain_deadline` and `drain_generation`, `agent_groups.state` (`active`, `deleting`, `deleted`) and `collections.deleted_at`.
- **Drain.** An apply that lowers `replicas` or removes a pool (a rename is a removal plus an addition) marks the members it no longer has `draining`, highest ordinal first, and removes their triggers at once. A draining member gets no new slots, runs (`member_binding`), claims (`member_draining`, also for acquiring transitions) or pool mail. Its current run keeps its bound request until the pool's `drain_timeout_seconds`; after that the reconciler cancels it through the same path as `tasks.cancel` (control request `drain.<member>.<generation>`), so uncertain effects stay `outcome_unknown`. Once the member has no unfinished run, its claims are released (`claim_expired`, reason `member_removed`, state per `on_claim_expiry`), its pending instance mail is re-addressed to its pool while the pool has active members and is otherwise dead-lettered with the usual notices, its pool mail is unbound, its triggers are removed, its principal is disabled and its state becomes `removed`. Scaling back up reactivates the same principal.
- **Reconciler.** `groups.converge` runs in the apply (or delete) transaction and again on every minute tick (`Scheduler.tick` → `groups.reconcile_all`) until nothing drains; `observedGeneration` then equals `generation`. Its state lives in SQLite, so a restart continues where it stopped. The design said one DBOS workflow per apply; the existing DBOS minute schedule (ADR-024) gives the same restartable convergence without a second workflow type.
- **Deletion.** `DELETE /v0.2/groups/{name}[?dry_run=true]` sets the group `deleting`, drains every member and returns `{change: deleting|deleted, members_draining, members_removed, waiting}`. The group becomes `deleted` when its last member is removed. Applying while it drains is refused (`409 group_deleting`); applying a deleted name revives it with the same member principals and a new generation.
- **Collections.** `DELETE /v0.2/collections/{name}[?dry_run=true]` (the supervisor, `groups.manage`) is refused while a group that is not deleted lists the collection (`409 collection_in_use`). It releases held claims (reason `collection_deleted`) and leaves a tombstone: records and history are kept, operations and groups no longer reach the collection, and the name cannot be applied again (`409 collection_deleted`).
- **Decisions accepted by the lead (2026-11-16; the owner may veto).**
  1. Convergence runs on the minute tick, with its state in SQLite, instead of one DBOS workflow per apply.
  2. A deleted collection's name cannot be reused.
  3. Mail for a removed member with no pool left is dead-lettered, with notices to the sender and supervisor, skipping disabled principals.
- **Operator-disabled members (follow-up, 2026-11-16).** Migration `m16_member_disable` (`down_revision = "m15_spend"`) adds `group_members.disabled_by_drain`, set when the drain disables a member's principal. Reactivation (scale-up or revival) re-enables only such principals. A principal an operator disabled, for example as a kill switch, stays disabled whether it was disabled while active or before its drain finished: the member becomes active, gets no triggers, its runs are refused, and the plan lists it in `members_disabled`. After the operator enables it, the next apply installs its triggers. Members removed before the migration are backfilled as drain-disabled. Test: `test_reactivation_re_enables_only_what_the_drain_disabled`.
- **Tests** (`apps/api/tests/service/test_group_drain.py`, 9 tests): idle members drained highest ordinal first and reactivated on scale-up; a busy member keeping its run until the drain timeout, then cancelled and removed with the generation observed; a renamed pool; a dry-run drain changing nothing; claims released and instance mail re-addressed to the pool; mail dead-lettered when no pool is left; no new claims for a draining member; group deletion with a busy member, `group_deleting`, and revival; collection deletion refused while in use, then a tombstone keeping records, with its name not reusable. Acceptance test 1 is now covered for scale-down, pool removal and deletion; the restructure with `migrate` is covered by slice 3. Not run on Debian.

### Slice 9: spend accounts and windowed expectations (implemented 2026-11-16, portable tests only)

- **State.** Migration `m15_spend` (`down_revision = "m14_group_drain"`) adds three tables:
  - `run_attempt_costs`: what each agent-run attempt reported spending (ADR-033), `NULL` when unknown. It is written in the attempt's finishing transaction for every agent run, in a group or not.
  - `spend_reservations`: one row per group-member run, with the group and pool window it is charged to. This is the decision's `spend_accounts`: an account is the manifest's `spend`, and its balance is the sum of its window's rows, so no account row needs upkeep.
  - `expect_window_reports`: one row per windowed expectation and closed window.
- **Admission.** In the admission transaction, a member run reserves its `max_cost_usd` against the group's and the pool's current window, when the group or pool sets `spend`. If either would exceed its ceiling, admission is refused with `429 budget_exhausted` and nothing is written. Trigger and journal admissions record the refusal like any other.
- **Settlement.** A terminal run's reservation settles to the total its attempts reported, which releases the unused part. If any attempt has no reported cost, or an attempt was lost before it finished, the state is `unknown` and the full reservation stays charged. Settlement is lazy: it runs when an account is next read at admission, so no terminal path of a run needs a hook.
- **Per-run cost.** `GET /v0.2/tasks/{id}/run` gains `spend`: each attempt's reported cost, the run's total (null when any is unknown), and the reservation with its windows, state and charged amount.
- **Windows.** `day` is the local calendar day and `week` the ISO week starting Monday, on the wall clock of the account's `timezone` (default UTC). Local midnights map to UTC with ADR-024's rules, so DST days are 23 or 25 hours long.
- **Windowed expectations.** `expect_window` entries gain `timezone` (default UTC). An entry needs `min`, `max` or both; `transition` is only for `records.transition`; and the operation must be one the pool's runs expose. The minute tick (step `cardea.m8.groups.windows`) checks each entry's most recently closed window once. It counts the pool members' successful, not deduplicated receipts of the operation settled in the window. A count below `min` or above `max` sends `expectation_unmet` or `expectation_exceeded` mail from the kernel runtime to the supervisor, with the counts and window as data. A run is never failed after the fact.
- **Per-run expectations** in the pool run template are ADR-029's `expect`, unchanged and already passed into every member run since slice 4. Since the review change to decision 4 below they also take `any_of` alternatives and `match`.
- **Lead decisions** (2026-11-16; the owner may veto each). After review on 2026-11-16 the lead accepted decisions 2 and 3, and computing balances without an accounts table; decisions 1 and 4 were changed as recorded after the list.
  1. **Reservation size.** A run reserves its `max_cost_usd` once, as decision 5.3 and acceptance test 8 say, not once per allowed attempt. A run with retries or approval continuations can therefore settle above its reservation; settlement charges what was reported. This is a metered bound, not a hard cap.
  2. **Charging window.** A run is charged to the window in which it was admitted, even if it settles in the next one.
  3. **Missed windows.** Only the most recently closed window is checked, so after downtime longer than one window the earlier windows are skipped, as with an ADR-024 `skip` misfire. Windows that began before the group was created are not checked. `expect_window` gains `timezone`, defaulting to UTC.
  4. **No alternatives in `expect`.** An "A or B" per-run expectation would change ADR-029's `expect` contract, which decision 5.4 keeps unchanged. It is a revisit item, not part of this slice.
- **Review changes (2026-11-16, lead; the owner may veto).**
  - **Decision 1 changed: overruns are stopped.** The single reservation at admission stays. But before a retry or an approval-continuation attempt starts, the run's group and pool accounts are checked in the windows it was charged to. Open runs count at their reservation or at what their finished attempts reported, whichever is more. If either account is at or over its ceiling, the attempt does not start: the run fails with `budget_exhausted`, an approved request it held becomes `void (budget_exhausted)`, the kernel mails the supervisor, and the reservation settles normally. Tests: a retry refused after the first attempt spends the ceiling, a retry with room left still runs, and an approval continuation refused once the account is spent.
  - **Decision 4 changed: alternatives are supported** through the [ADR-029 amendment](029-supervisor-schedules-expectations-and-run-evidence.md#amendment-2026-11-16-alternatives-and-argument-match): `any_of` and `match` in per-run `expect` and in `expect_window`. A windowed `any_of` is met when one alternative's count is within its bounds; its mail lists every alternative's count.
- **Tests** (`apps/api/tests/service/test_group_spend.py`):
  - with a group ceiling of twice a run's `max_cost_usd`, the third concurrent admission is refused and leaves nothing;
  - a settled run releases its unused reservation, so a refused admission later succeeds, and an unknown cost keeps the full reservation;
  - a pool ceiling is its own account, in its own timezone and window;
  - runs outside groups record their cost and reserve nothing;
  - day and week windows follow the local calendar across DST;
  - invalid timezones and expectations without bounds are refused;
  - at window close the supervisor gets one `expectation_unmet` and one `expectation_exceeded` message, a met entry sends nothing, a later tick sends nothing again, and the run stays succeeded.

  Acceptance test 8 is covered portably. Not run on Debian.

### Slices 10 and 11: approval-gated transitions; reference package and examples (implemented 2026-11-16, portable tests only)

- **Slice 10 audit.** Gated transitions compile to ADR-036 rules on `records.transition` (#41) and wait inside agent runs (ADR-036 slice 4, #40). Acceptance test 2 now runs end to end in `apps/api/tests/service/test_worked_examples.py`:
  - **Approve:** the held `approve` waits in the risk agent's run, a desk approver holding `approve` on `record:orders/approve` decides, and the continuation runs it as `apr-01`.
  - **Reject:** a human rejection leaves the order `proposed`, and the run resumes being told so.
  - **Expire (the gap this slice filled):** an undecided request expires, the run resumes with `on_expiry: resume`, and the risk agent then moves the order to `expired`. The example's risk pool now holds `record:orders/expire` for this.
  - **Placement across a crash:** an attempt dies after placing, and the retry's placement is deduplicated by the `/order_ref` effect scope, so the broker sees one order.
  - **Fill as an event:** the broker's fill arrives as a signed ADR-035 webhook (`trigger.fills.json`, host-owned) that wakes the execution member, and a redelivery is a duplicate.

  No kernel change was needed.
- **Slice 11.**
  - **Reference package.** The fake `vcs.*`, `ci.status`, `risk.check`, `market.quotes` and `broker.*` operations are the installable reference package `packages/cardea-reference-ops`. It has ADR-023 descriptors, `cardea.operations` entry points, and an idempotency scope and an in-memory reconciler on every effect. It has no network.
  - **Examples as files.** Both worked examples are files in `examples/teams`: collections, group manifests and the fill trigger. `make teams` walks through them on a throwaway kernel, and `make teams-test` keeps the walkthrough working.
  - **Tests.** `test_worked_examples.py` and `test_state_machines.py` load the package and the files. A test installs the package as a host would, with descriptors in a private `operations_dir` and handlers and reconcilers resolved from the installed entry points.
- **Acceptance test 1** (restructure by configuration only), now that slice 8 is on main. `test_software_team_review_gate_then_restructure` runs a work item through `open → ready → in_progress → in_review → in_progress → in_review → done`, then changes only the configuration:
  - `dev` goes to 4 replicas and `product` is removed;
  - a state `blocked` is added with two transitions;
  - `cancelled` is removed with `migrate` to `done`.

  The two dry-run plans list exactly those changes and write nothing. On apply:
  - the cancelled record migrates, with a `migrated` history event;
  - `product.0` drains while its in-flight run finishes with its bound request unchanged;
  - the tick reconciler removes and disables `product.0`, and `observedGeneration` converges.

  No code changes between the two configurations.

## Verification

All slices have portable tests only. Acceptance tests 1–10 pass portably: 1 and 2 in `test_worked_examples.py`, 3 and 4 in `test_claims.py`, 5 in `test_mailboxes.py`, 6 in `test_groups.py`, 7 in `test_state_machines.py`, 8 in `test_group_spend.py`, 9 in `test_context_sources.py` and 10 in `test_journal_triggers.py`. The status moves to verified after the Debian runs in the [Debian acceptance checklist](../acceptance/debian-adr-034-037.md).

**Slice 1 (2026-11-09), implemented, portable only.**
- *Implemented:* migration `m10_records` (`down_revision = "m9_approvals"`); `Collection` documents with `PUT /v0.2/collections/{name}` (`groups.manage`, generation, `?dry_run=true`) and `GET`; JSON-Schema-validated records with labels and links; built-in `records.create`, `records.get`, `records.query` and `records.update` as in-process operations on the per-attempt tool endpoint and as operation tasks, receipted by the invocation core with an ADR-026 scope on create and a history-based reconciler for interrupted writes; compare-and-set on `version`; CEL write guards for `create` and `update` through `cardea.service.approvals.compile_condition` with the guard variables, failing closed; append-only `record_events` with `GET /v0.2/collections/{name}/records/{id}/events`; `record:<collection>/<action>` grants under the live ceiling.
- *Tests* (`apps/api/tests/service/test_records.py`, 25 tests): compare-and-set conflict; schema and size validation; guard refusal and fail-closed evaluation errors; history immutability (`UPDATE`/`DELETE` refused by SQLite triggers); per-call grant checks, another collection's grant, undelegable grants and revocation between admission and dispatch; an idempotent retried create in one idempotency context; reconciliation from history; and an agent run that uses record grants over the real per-attempt MCP endpoint.
- *Not yet:* claims (slice 2, below), state machines, transition guards, mailboxes, context sources, spend; collection deletion; host-owner provisioning of collections.

**Slice 2 (2026-11-09), implemented, portable only.**
- *Implemented:* the collection `claims` section (`lease_seconds` 300 s–30 days, default 4 h; `max_per_holder`; `max_followups`; `standalone`); `records.claim` (atomic in one `BEGIN IMMEDIATE` transaction, idempotent re-claim renews, `record_claimed`, `claim_limit`), `records.release` and `records.claimed` under `record:<C>/claim` and `record:<C>/read`; guards for `claim` and `release`; write fencing on held records by default (`records.update` succeeds only for the holder with the current `claim_epoch`: `claim_lost` for the holder without it or with a stale one, `record_claimed` for anyone else; `claims.fence_writes: false` opts out, and an explicit `claim_epoch` is always checked), and `records.release` with `claim_epoch`; the caller's `group` and `pool` in guards; renewal at attempt start (deadline + 120 s) and on run success (full lease), never on failure; the expiry sweep on the trigger tick (epoch incremented, `claim_expired` history row, journal event `record.claim_expired`); follow-up wakes for idle group members from their first time trigger, request ID `<holder>.claim.<record_id>.<epoch>.<n>`, at most `max_followups` per epoch and reset by any holder event; the apply-time lease bound at group apply and at collection apply (`claim_lease_too_short`); escalation mail to the supervisor when a claim lapses after its follow-ups (`mailbox.send` gains `from_kernel`, which lets kernel mail reach a supervisor). No migration: slice 1's columns suffice.
- *Tests* (`apps/api/tests/service/test_claims.py`, 15 tests): twenty concurrent claims from two members with one winner; disabled, non-standalone and limit refusals; epoch and idempotency context in outputs and `records.claimed`; the claim grant; expiry within lease plus one tick, `claim_lost` for the old holder, a new epoch for the next; holder writes and release; an unswept lapsed claim; renewal by re-claim, attempt start and success; an idle member keeping its claim through two follow-ups and then lapsing with `followups_exhausted` and mail to the supervisor; a failing member losing its claim within lease + 60 s; the lease bound at group and collection apply; default write fencing (non-holder, holder without epoch, stale holder after expiry and re-claim, unswept lapsed claim), the `fence_writes: false` opt-out and its digest. `tests/service/test_mailboxes.py` checks that agents and the HTTP API cannot set `from_kernel`. Acceptance tests 3 and 4 are covered portably, except the daemon kill (restart) in test 3.
- *Deferred:* `records.claimed` as a byte-budgeted context source (slice 6); kernel events as trigger sources (slice 7). The sweep scans held records without a lease index.

**Slice 3 (2026-11-09), implemented, portable only.**
- *Implemented:* migration `m13_state_machines` (`down_revision = "m12_journal_triggers"`: `records.claim_transition`, `record_events.detail_json`, `approval_requests.approval_resource`); the collection table (`states`, `initial`, `terminal`, `transitions`, `migrate`), checked at apply (known states, no exit from a terminal state, distinct names, the reserved names `create`, `read`, `update`, `claim` and `release`, claim effects only with `claims`, `on_claim_expiry` only with `acquire`, approval rules compiled under ADR-036's CEL limits); records created in `initial`; `records.transition {collection, record_id, transition, claim_epoch?, receipt_id?, args?}` under `record:<C>/<transition>`, checking the from state, the guard (shared evaluator, `args` = the transition's `args`, failing closed with `guard_refused`), the claim effect, and the receipt evidence; the acquiring transition's `on_claim_expiry` applied by the sweep and by inline expiry; `migrate` moves applied in the collection's PUT transaction as `migrated` history and refused without a mapping (`409 state_occupied`), with the moves in the (dry-run) plan; records without a state adopted into `initial` when a collection gains a table; `transitioned`, `claimed`, `released`, `claim_expired` and `migrated` journal events in CloudEvents shape (`type` `cardea.record.<kind>`, `subject` `<collection>/<record_id>`, `source` `cardea://<namespace>`; transition data `{from, to, transition}`), the shape slice 7 consumes; approval gates compiled to ADR-036 rules on `records.transition` (`args.collection == 'C' && args.transition == 't'`, combined with the gate's `when`) and decided under the resource-qualified `approve` right, which the request records as `approval_resource`. The lease bound now covers pools granted an acquiring transition.
- *Interpretations, accepted by the lead on 2026-11-16 (the owner may veto):* (1) `claim: release` requires the current epoch when the holder releases, and otherwise lets the transition's grant and guard decide, so a reviewer can close held work (example A's `approve` and `cancel`); (2) a cited receipt "names this record" when the call's `record_id` argument is the record's ID or its idempotency context is `<record_id>.<epoch>` for the record's current claim epoch, so evidence from a claim that was lost and reacquired does not count (added 2026-11-16); (3) with `in: same_task` an omitted `receipt_id` cites the task's latest successful call of the operation for this record, because agents see outputs, not receipt IDs; `in: same_caller` with `window_seconds` accepts the caller's call from another task; (4) a gate's `when` sees the `records.transition` call arguments; (5) a gated transition waits for approval: a single-operation task as ADR-036 slice 2 defines, an agent run as slice 4 defines (the run parks and its continuation runs the transition as `apr-NN`, rechecking `approve` on `record:<collection>/<transition>`).
- *Tests:* `apps/api/tests/service/test_state_machines.py` (24 tests): invalid tables; records starting in `initial`; per-transition grants, from states and unknown transitions; guard refusal and fail-closed errors; history detail and the CloudEvents journal event; acquire, holder and release effects with `claim_lost` and `claim_limit`; `on_claim_expiry` after expiry with a new epoch; receipt requirements (missing, another record, another caller, another operation); `migrate` with dry-run plan and `state_occupied`; adoption into `initial`; the approval gate decided only by the resource-qualified approver (an operation-level `approve` on `records.transition` is refused with `approver_denied`); approval rules for agent runs. `apps/api/tests/service/test_worked_examples.py` runs both worked examples end to end with real group manifests, member runs over MCP and a fake operations package (the review gate; propose, reject, human approval, a crashed placement deduplicated on retry, fill, reconcile, a risk-limit refusal) with no Cardea change between them. Acceptance test 7 is covered; tests 1 and 2 were then covered in part (no restructure, no event triggers, approval waits outside agent runs); slices 10 and 11 complete them.

## Limits

- Fencing ends at Cardea's invocation boundary. It cannot stop a stale harness process between tool calls; the run's lease and `claim_lost` stop it at its next call.
- Pool addressing picks the first member to run, not the least loaded.
- Collections and mailboxes are per namespace. Cross-namespace handoff remains ADR-021's separately admitted task.
- Follow-up wakes spend model budget while a holder waits; `max_followups` and the budgets bound that cost.
- Spend ceilings are metered, not provider bills.

## Revisit

Revisit if:
- a domain needs hierarchical or parallel states, in which case evaluate SCXML;
- an external tracker gains conditional writes and a deployment wants it authoritative;
- DBOS or A2A gains durable store-and-forward to a logical recipient;
- groups must span hosts, which breaks the single-writer claim argument;
- runs need more than 64 KiB of context, or retrieval instead of recency;
- approver sets need relationships that grants cannot express, in which case evaluate OpenFGA (as ADR-036 says);
- human recipients need to acknowledge mailbox notices (slice 5 decision 4);
- journal triggers need to wake faster than the minute tick, for example an immediate nudge when mail is sent (slice 7 decision 1);
- a deployment needs kernel journal events in one namespace to trigger groups in another (decision 6 keeps them namespace-local);
- group names must repeat across namespaces, which needs namespaced member principal IDs (slice 4 refuses the clash).

## Carried decisions

The lead decided these on 2026-11-08 for the first version, and they still apply; the owner may veto any of them.

1. Groups and collections are managed by a supervisor only in the first slices. Host-owner provisioning comes later.
2. Item lifecycles are configuration. The first version's fixed lifecycle is replaced by decision 3; labels remain for domain stages.
3. An observed external event never transitions a record by itself; agents do.
4. `groups.manage` may create member principals of exactly the form `<group>.<pool>.<n>`, runtime-bound, in the supervisor's own namespace.
5. Defaults: a 4 h claim lease with follow-up wakes and the apply-time check, and a 24 KiB context budget.
6. Only a dead letter notifies the sender; redelivery does not.

## Decisions settled in review (2026-11-09)

The lead decided these on 2026-11-09; the owner may veto any of them.

1. **Collections are separate documents.** They can be shared across groups, and a group references the ones it uses (decision 2.1).
2. **Resource-qualified `approve`** (for example `record:orders/approve`) is an amendment to ADR-036, because ADR-036 owns approvals. See [ADR-036, Amendment (2026-11-09)](036-approval-waits.md#amendment-2026-11-09-resource-qualified-approve) and decision 3.2.
3. **CEL guards** use the same evaluator and the same static limits as ADR-036 slice 1:
   - no comprehension macros;
   - a 512-character cap;
   - a fixed function list;
   - fail closed.

   A failing guard refuses the transition (decisions 2.3 and 3.1).
4. **Mail requires `mail:<address>` grants.** There is no implicit any-to-any mail within a namespace (decision 4.2).
5. **Kernel journal events stay namespace-local** for now. Cross-namespace triggering is a revisit item (decision 6).

Decided by the lead on 2026-11-09 in the review of slice 2 (claims); the owner may veto:

6. **Write fencing is the default.** While a record is held, a write succeeds only for the current holder presenting the current `claim_epoch`. The holder without it, or with a stale one, gets `claim_lost`; anyone else gets `record_claimed`. A collection opts out with `claims.fence_writes: false`, which leaves held records writable by whoever the grant and guards allow. Unheld records behave as without claims.
7. **Follow-up wakes use the member's first trigger template of either kind** (time or journal) since slice 7, so a member with only event triggers keeps its claim through follow-ups.
8. **Kernel mail to a supervisor is kernel-internal.** `mailbox.send(from_kernel=True)` is set only by the kernel itself (the claim escalation). Neither the `mailbox.send` operation nor `POST /v0.2/mailbox` accepts it; both refuse the field.

## Amendment 2026-11-21: supervisor oversight and the kill switch

- **Oversight.** A task's supervisor may inspect it (`tasks.inspect`), read its events (`events.read`) and cancel it (`tasks.cancel`) under the supervisor's own live authority in the task's namespace (supervisor and platform), whether or not the task's grants include those rights.
  - Before, these checks went through the task's ceiling, so a group's supervisor could not read or cancel its members' runs, whose grants hold no task rights.
  - The task itself, its agent and anyone else gain nothing: they keep the full ceiling check. `tasks.resume`, which lets a task act again, still needs the task's grant.
- **Disabling a supervisor cancels its tasks.** When provisioning newly disables a principal, the kernel records a host-owner cancel (`disabled.<policy revision>`) for every unfinished task that principal supervises, in the provisioning transaction. Running sessions stop at once rather than continuing until their next authority check fails, and re-provisioning the same disabled principal signals nothing again.
- The team kit's `pause` relies on this: it disables the supervisor and does nothing else.

- **Resuming wakes interrupted holders.** A cancel of this kind leaves the holder's claim with no run, and it may be anywhere in its lease. Follow-up wakes (decision 2.4) wait for half the lease to pass, so after a resume the holder could sit idle for hours. A holder whose latest run was cancelled by `disabled.*` is now due for a follow-up on the first tick once the supervisor is enabled again. The follow-up is counted against `max_followups` as usual. While the supervisor stays disabled, admission refuses the follow-up and nothing is counted. Once the follow-up is admitted it becomes the holder's latest run, so each interruption wakes the holder once.

## Amendment 2026-11-21: transitions that record their evidence

- **Finding.** In the dev-team dry run, the developer's `submit` moved the item to `in_review`, but the PE, woken by the transition, could not find the pull request. The collection's `change` field stays empty unless the developer also writes it.
- **Decision.** `requires_receipt` gains an optional `sets`: `{field: JSON pointer}` into the cited call's output. The transition copies those values into the record's data in the same transaction.

  ```yaml
  requires_receipt: {operation: vcs.open_change, in: same_task, sets: {change: /number}}
  ```

  - The cited receipt is the one the requirement already selects and checks.
  - The new data must still match the collection's schema and size limit (`record_invalid`, `record_too_large`).
  - A pointer the output lacks refuses the transition (`receipt_result_refused`).
  - Each field must be declared in the schema's `properties`. This is checked at apply.
  - **Compatibility.** A requirement without `sets` keeps its stored form and digest.
- **Review evidence names the record.** `vcs.review` takes an optional `record_id`, like `vcs.open_change`. Without it a review could not satisfy the receipt check that it was made for the record.
- **The team kit** ties `request_changes` to a `vcs.review` with `state == 'CHANGES_REQUESTED'`, as `approve` is tied to `APPROVED`. Its PE instructions say to read the pull request from `data.change`.
- **Events refused while a principal is disabled wait.** A journal trigger that is refused with `principal_disabled` now keeps that event as its one pending wake, rather than consuming it. This happens, for example, while a paused team's supervisor is disabled. The refusal is recorded once. The trigger admits the event on the first tick after the principal is enabled again. A later refused event replaces the pending one, so a pause leaves at most one wake per trigger. Every other refusal is still final history.

## Amendment 2026-11-22: refusals that say what is wrong with a transition

- **Finding.** An agent called `records.transition` with `transition: "ready"`, the name of the target state; the transition into `ready` is `triage`. The grant `record:<C>/ready` was checked before the name, so the call was refused with `task_grant_denied`. The agent concluded it lacked permission and worked around the table by adding a label.
- **Decision.** When the caller lacks the grant `record:<C>/<name>` and `<name>` is not a transition of the collection, the refusal is `transition_unknown` instead of a permission code, provided the caller's live ceiling holds some other `record:<C>/<action>` grant. The message names what to use:
  - for a state name, the transition into it: `"ready" is a state, not a transition; the transition into it is "triage"; from state "open" use "triage" or "broken"`;
  - for any other name, the transitions from the record's current state: `Collection work has no transition "nope"; from state "open" use "triage" or "broken"`.
  - The same message replaces the bare `transition_unknown` a caller got when granted a name the table lacks.
  - The hint comes first because an agent sees at most 200 characters of a refusal.
- **Ordering.** A caller with no live grant on the collection still gets the permission refusal and learns nothing of the table, not even whether the name exists. A transition that exists but is not granted is still a permission refusal.
- **Permission refusals name what refused.** A denied transition's message names the grant it lacked, where the live ceiling lacked it (`task`, `platform`, `supervisor_allow`, `supervisor_delegate`) and the caller, with its group pool when it is a member: `Operation is outside explicit task grants: record:work/triage is not held by the task; caller a1 (pool team.builders)`. The code is unchanged.
- **Guard refusals name the guard and the caller.** `guard_refused` names the transition (or collection action) whose guard refused, the caller and its pool, and the guard expression (first 120 characters): `Transition triage guard refused this call for a1 (pool team.builders): args.priority > 0`. A caller holding the grant already holds the right to the table, so the expression discloses nothing new.
- **Tool text.** The `records.transition` description tells agents to name a transition of the table, not the target state.

## Amendment 2026-11-22: member placeholders in run instructions, and developers that keep working

- **Finding.** A team-kit dev team with three developers and several ready items wasted runs:
  - every developer woke on the same `triage` event and tried `start` on the same first item, and the losers ended their runs while other items were ready;
  - a developer that merged its approved item ended its run instead of starting a ready one;
  - a developer held an approved item whose pull request another member had opened, so `vcs.merge` refused with `merge_not_opener`. The cause: a claim that lapses (decision 2.4, the 2026-11-17 amendment) returns the item to `start`'s `on_claim_expiry`, `ready`, whatever its state, and `data.change` stays. The next developer starts it at a new epoch. If it pushes to the earlier branch, `vcs.open_change` returns the existing pull request, whose oldest receipt names the first developer as opener.
- **Decision: placeholders.** In a pool's `run.instructions`, `$member`, `$pool` and `$group` stand for the member's principal ID, pool address and group, as they already do in trigger `subjects`. The kernel substitutes them when it compiles each member's trigger. Instructions without them compile unchanged, with the same trigger digests.
- **Decision: the team kit's developers.**
  - They work until nothing is left in one run: merge, rework, then take ready items, and go back to taking an item after each merge or submit.
  - Developer `n` tries the `k` ready items from position `n mod k`, in `records.query` order. It moves past a start lost to another developer, and gives up after three refusals, when none is ready or on `claim_limit`.
  - `max_per_holder` is 2, so one item can wait in review while its developer works on the next.
  - Each developer pushes to its own branch per claim, `agent/<group>/<record_id>-<claim_epoch>`, and opens its own pull request. It may start its coding session from the earlier holder's branch.
- **`vcs.merge` keeps its opener rule.** Letting the claim holder merge another member's pull request would need `vcs.merge` to read record claims, which the vcs package cannot see, and it would weaken an accountability check for a case the kit can avoid. The PE's approval at the reviewed head is still required, unchanged. A developer refused with `merge_not_opener` tells the team lead.
- **Open.** A lapsed claim on an `in_review` or `approved` item returns it to `ready`, so the review is lost. Whether `on_claim_expiry` should apply only from the acquiring transition's own target state is a kernel question for a later change. *Settled by the next amendment.*

## Amendment 2026-11-22: a lapsed claim keeps the state that later transitions reached

- **Finding.** A claim that lapsed set the record to the acquiring transition's `on_claim_expiry`, whatever its state. In the team kit, an item whose developer lost its claim while the item was `in_review` or `approved` went back to `ready`, and the review and approval were lost.
- **Decision.** `on_claim_expiry` undoes the acquisition, so it applies only while the record is still in the acquiring transition's target state (`to`). Once later transitions have moved the record on, a lapse keeps its state. As before, the holder is cleared and the epoch incremented, so the old holder is fenced (`claim_lost`). The `claim_expired` event's `from` and `to` are then equal.
  - **Why `to` and not a list of states:** being in the acquiring transition's target means no later transition recorded any work, so going back loses nothing. Any other state is the result of a transition (a submit, a review, an approval) that the table's author meant to keep. The rule needs no new field and holds for every table.
  - A record that came back to the target state later, for example `in_progress` again after `request_changes`, counts as in it, and a lapse there returns it to `on_claim_expiry` as before. Nobody is working on it.
  - Both expiry paths, the sweep and the inline expiry a transition performs on a lapsed claim, share this rule. So do drain releases (`member_removed`).
- **The team kit.**
  - `start` now also leaves `in_progress`. If the PE requests changes on an item no one holds, the item is in progress with no holder, and any developer may start it at a new epoch.
  - An approved item no one holds is merged by the developer that opened its pull request. `merge` releases a claim no one holds, and its `vcs.merge` receipt still has to come from the opener. Other developers' `vcs.merge` calls are refused with `merge_not_opener`, and their instructions say to leave such an item to its opener. If that developer is gone, the team lead cancels the item and files it again.
  - The PE's approval at the reviewed head is still required.
- **No migration.** The rule reads the stored spec and `records.claim_transition`, which `m13_state_machines` already added. Stored data and its shape are unchanged. Records already sent back to `ready` under the old rule stay there.
- **Tests.**
  - `test_state_machines.py`: a lapse after `submit` keeps `review` with no holder, and a guard-allowed `approve` then closes it. The existing test still sends a lapse in the acquiring transition's own target state back to `on_claim_expiry`.
  - `test_team_kit.py`, three cases:
    - a lapse in progress returns the item to `ready`;
    - a lapse in review keeps `in_review` with its pull request; changes requested leave it in progress with no holder; another developer starts it, opens its own pull request, is approved and merges it;
    - a lapse when approved keeps the approval; another developer's merge is refused with `merge_not_opener`, and the opener merges it without holding it.

## Amendment 2026-12-05: only work on the claimed item renews it

- *Observed:* a developer held two work items for about three days without acting on either. Every one of its runs succeeded, and a successful run renewed all of the holder's claims to the full lease. Its runs read the inbox and the board and stopped, about 1,900 of them across the team in 72 hours, so the follow-ups, the lapse and the supervisor's notice never happened. A blocked holder never said what it was waiting for, and nothing reached the team lead.
- *Decision:* a successful run renews a claim to the full lease only if the run made progress on it. Progress means a successful `records.update` or `records.transition` of that record, or a successful call with an effect outside mail and records: code sessions, branches, pull requests, environments. Context calls, read-only calls, mail and writes to other records do not count. A renewal also resets the claim's follow-up count. A run without progress keeps the claim's current expiry. Attempt-start renewal and re-claim renewal are unchanged.
- Follow-ups are spread over the lease's second half. Follow-up *k* of `max_followups` *m* is due when at most `lease × (m − k + 1) / (2m)` is left: the first at half the lease, the last at `lease / (2m)`. A holder that renews nothing therefore cannot use all its follow-ups on consecutive ticks.
- Team kit: a lapsed work claim (`record.claim_expired` on `work/`) wakes the team lead through a named `lapsed` trigger. The team lead's instructions say how renewal works and that a lapse needs a decision.
- *Bound:* a holder that keeps running without progress loses the claim at most one lease after its last progress, plus a minute tick. That is 4 hours with the team kit's lease.
- *Verification:* `test_claims.py`: progress classification; idle runs do not renew; the spaced follow-ups; an idle holder is woken twice, keeps its original expiry, then lapses with the supervisor's notice. `test_team_kit.py`: the team lead's `lapsed` trigger.

## Amendment 2026-12-05: a holder says whose answer it waits for

- *Observed:* a developer that could not go on kept holding its item and waited for a reply. The reply never came, because the team lead never relayed the answer it had been given. The item showed `waiting_on` as not recorded, so neither the board nor the owner could see the wait.
- *Decision (team kit):* a work transition `wait` (`in_progress` → `in_progress`, `claim: holder`, developers only). Its guard requires `args.waiting_on` to be one of `tl`, `owner`, `pe` or `ux`, and the existing `waiting` fields record it. The holder keeps its claim, and the transition counts as progress once. A claim with no progress after the wait still lapses, so a wait that is never answered reaches the team lead (`lapsed`) and the supervisor.
- A named `waited` trigger wakes the team lead on that transition. The team lead's instructions put items waiting on it first, and say that an answer it receives goes to every member waiting for it in the same run.
- *Verification:* `test_team_kit.py`: the transition refuses a missing or invalid `waiting_on`, keeps the claim and records the wait; the team lead's `waited` trigger.

## Amendment 2026-12-05: a waiting item reminds whoever it waits on, and host failures keep mail

- *Observed:* a developer waited on the team lead for about four hours. A deploy brought the team lead new operations, `vcs.close_change` and `vcs.hand_over`, but their workers could not start, so every call ended `outcome_unknown` and every team lead run failed `reconciliation_required`. Each of the developer's two questions was received by three of those failed runs and was dead-lettered. The `waited` trigger had woken the team lead once. The team lead's other wakes kept saying "pending reconciliation", and `repoint` was refused because the item was `in_progress`.
- *Decision (mailbox):* when a run fails for the host's reasons and not its own (`reconciliation_required`, `attempt_abandoned`, `checkpoint_missing`), its deliveries can be delivered `4 × max_deliveries` times before they are dead-lettered. Ordinary failures keep `max_deliveries`.
- *Decision (turn reminders):* the per-minute claim tick also wakes the member whose turn it is. An `in_progress` or `in_review` work item with `waiting_on` set to `tl`, `pe` or `ux` admits one run for the first active member of that pool in the holder's group for every hour it has waited, at most 6 per turn. The run starts from the member's first trigger template, with provenance `turn: work/<id>`. The request ID names the member, the item, the turn's `waiting_since` and the interval, so a member that is busy is retried on the next tick and no interval is admitted twice. A developer's turn is not reminded this way: its claim follow-ups already wake it.
- *Decision (team kit):* `repoint` also runs from `in_progress`. A transition into review that cites `vcs.hand_over` gives the turn to the item's first required reviewer and clears `reviewed_by`, because the new change's review starts over.
- *Verification:* `test_mailboxes.py`: host-failed runs keep the mail past `max_deliveries`. `test_team_kit.py`: `repoint` from `in_progress` moves the turn to the reviewer; a waiting item reminds the team lead once per hour, never twice per interval.

## Amendment 2026-12-05: developers review each other's items

Review was the bottleneck: only the principal engineer and the team lead could review, and only the team lead moved items to `ready`. The team kit now works like this:

- **Peer review.** The `dev` pool holds `record:work/approve`, `record:work/request_changes`, `vcs.review` and `vcs.comment`. The `approve` and `request_changes` guards admit a developer only when `caller.id != record.holder`: never its own item, checked live by the kernel on every call. A developer's `vcs.review` uses the reviewer token (`review_pools` in the `personal_access_tokens` credentials; its other calls keep the author token), and `allow_approve` names the pool. Idle developers review before they stop.
- **Risky paths.** Changes to the kernel's service code, migrations, and policy and permissions need an approval by the principal engineer or the team lead. This is in the reviewers' instructions, not a kernel guard: a guard cannot see paths. The kernel still refuses an approval with failing or missing checks, and the UX pass for page changes stays.
- **No triage gate.** `start` also takes `open` items. The team lead keeps the open items in priority order (and splits or cancels); developers start the top unblocked one. Blocked means the body names an unfinished dependency item, or a page item has no approved mock. `triage` (ready) stays as an optional mark.
- **Team lead.** It no longer reviews by default, only when the queue is backed up. Its board queries now ask for 100 items and follow `next_cursor`, so no open item is cut off.

## Amendment 2026-12-06: only work in progress counts toward the claim limit, and approved mocks finish

- *Observed:* three developers sat idle while two items were ready. Each held two items, the limit. Four of those six were only in review, and three of them were mock items whose mocks the owner had already approved. A mock's pull request is never merged, so nothing moved those items on: they stayed in review, marked as waiting on the owner, and kept their developers' claims.
- *Decision (kernel):* a collection's `claims` section takes `limit_states`, the states whose held records count toward `max_per_holder`. Without it every held record counts, as before, and an absent field leaves the stored spec and its digest unchanged. Every name must be one of the collection's states.
- *Decision (team kit):* the work collection counts only `in_progress`, so a developer whose items wait in review starts the next one. With the email component, a new transition `finish_mock` (in progress or in review to done, releasing the claim) lets the team lead finish an item that is itself a mock once `decisions` holds its `Mock approved` decision. It cites a `vcs.close_change` of the mock's pull request in the same run, and `vcs.close_change` takes an optional `record_id` (recorded in the receipt only) for that citation. The team lead is woken by the decision, closes the pull request, finishes the item and makes sure a build item exists for the page. Developers check `decisions` for an approved mock, never a note that says one is missing.

## Amendment 2026-12-07: the UX designer builds page-only items

- **Requirement.** The UX designer could only write mocks under `docs/mocks/`. Pages built by different developers drifted apart: the dashboard's tabs ended up in three different styles, and the role that owns the design could not fix them.
- **Decision.** The team kit lets the UX designer build items that change only how pages look: markup, styles, layout, copy, and the page scripts and tests that go with them. It uses the same work flow as a developer. `start` and `wait` are guarded to developers and the UX designer, and the UX pool gets `start`, `submit`, `resubmit`, `merge`, `wait` and `vcs.merge`. Anything behind the page stays a developer's.
- **Review.** Its pull requests are still approved by a developer or the principal engineer, never by itself. It still posts its own `UX REVIEW: PASS` at the head. It authors with the bot credential and reviews with the reviewer credential (`review_pools`), as developers do, so a reviewer's approval counts on what it opens.
- **Unchanged.** Mock pull requests still change only `docs/mocks/` and are never merged.
