# Getting started

Cardea is a kernel for agent work. It runs tasks under explicit authority and records every tool call with an intent, a receipt and an idempotency scope. An agent run is driven by a pluggable *harness* (Claude Agent SDK, OpenCode, …) whose only tools are your installed operations, served to it over a per-attempt MCP endpoint.

```mermaid
flowchart LR
    C[Client or trigger] -- "POST /v0.2/agent-runs" --> K[Cardea kernel]
    K -- "authority, lease, bounds" --> K
    K -- "prompt, MCP URL + token, bounds, model" --> H["Harness<br/>(claude-agent-sdk | opencode)"]
    H -- "model calls" --> P["Provider<br/>(Anthropic, OpenRouter, Ollama, …)"]
    H -- "tools/call over MCP" --> E["Per-attempt MCP endpoint<br/>(loopback, bearer token)"]
    E --> K
    K -- "intent → receipt" --> O["Installed operations<br/>(in-process or confined worker)"]
    K -- "output, evidence, receipts" --> C
```

Setup (install, identity, provisioning) is covered by the [M1 quickstart](m1-quickstart.md) and the [operations guide](operations.md). Operations are installed as descriptors ([ADR-023](decisions/023-installed-operation-registry.md)). Harnesses are installed in `/etc/cardea-host-harnesses.json` ([ADR-033](decisions/033-pluggable-agent-harnesses.md)).

Every request below is JSON sent to the kernel API, over its Unix socket or its TLS listener. Each carries `Authorization: Bearer <token>` and `X-Cardea-Auth: spiffe|oidc`. From Python, use `cardea.service.client.KernelClient`. From the shell, `python -m cardea.service submit-agent-run --socket … request.json`. The examples assume a supervisor with permission for the listed grants in namespace `team`, and an agent principal `agent-1`.

Every task needs `objects.read` and `objects.write`. Agent runs also need `models.invoke`, every exposed operation (except the built-in `records.*` operations, which `record:<collection>/<action>` grants authorize; see use case 8), and the harness grant (`harness:<id>`) when a harness registry is installed.

## 1. Run one operation

`POST /v0.2/operation-tasks`

```json
{
  "request_id": "search-1",
  "agent_id": "agent-1",
  "namespace": "team",
  "objective": "Find new listings",
  "operation": "listings.search",
  "arguments": {"query": "two bedrooms"},
  "grants": ["objects.read", "objects.write", "listings.search"]
}
```

**You get:**
- `202` with a `TaskView`: `task.state` is `queued`.
- `GET /v0.2/tasks/{task_id}/run` then shows `state: "succeeded"`, `output` (the operation's own output) and one receipted call (`operation_id: "execute"`, `calls_total: 1`).
- Retrying the same `request_id` with the same body returns the same task. Changing the body is `409 request_conflict`.

## 2. An agent run with context operations

`POST /v0.2/agent-runs`

```json
{
  "request_id": "recap-1",
  "agent_id": "agent-1",
  "namespace": "team",
  "objective": "Daily recap",
  "instructions": "Summarise what changed since the last recap and send it to the team channel.",
  "operations": ["listings.search", "messages.send"],
  "context": [{"operation": "notes.recent", "arguments": {"limit": 5}}],
  "expect": [{"operation": "messages.send", "min_calls": 1, "max_calls": 1}],
  "grants": ["objects.read", "objects.write", "models.invoke",
             "listings.search", "messages.send", "notes.recent"],
  "max_turns": 20, "max_tool_calls": 30, "max_cost_usd": 0.5
}
```

**You get:**
- Before the session, Cardea calls `notes.recent` (receipt `ctx-01`) and puts its output in the prompt as a `<context>` block ([ADR-031](decisions/031-agent-run-context-operations.md)).
- The harness sees exactly two tools, `listings-search` and `messages-send`. Each call is receipted as `call-0001`, `call-0002`, ….
- The run succeeds only if `messages.send` succeeded exactly once.
- `GET /v0.2/tasks/{id}/run` shows `output.text`, `turns`, `cost_usd`, `harness`, `model` and the calls in order. Responses stay under a size cap:
  - calls come one page at a time, with previews of their arguments and results; `calls_total` counts them all, and you pass `calls_next` as `?after=` for the next page;
  - a large output is trimmed (`output_truncated: true`), and `GET /v0.2/tasks/{id}/output` returns it whole.
- `GET /v0.2/tasks/{id}/agent-receipts` pages through the full receipts the same way.

## 3. A scheduled agent run that must send one message

`PUT /v0.2/triggers/daily-recap` (needs `tasks.schedule`)

```json
{
  "trigger_id": "daily-recap",
  "supervisor_id": "supervisor-1",
  "schedule": "30 8 * * 1-5",
  "timezone": "Europe/Paris",
  "misfire": "run_once_late",
  "template_kind": "agent-run",
  "template": {
    "agent_id": "agent-1",
    "namespace": "team",
    "objective": "Daily recap",
    "instructions": "Send today's recap to the team channel.",
    "operations": ["messages.send"],
    "expect": [{"operation": "messages.send", "min_calls": 1, "max_calls": 1}],
    "grants": ["objects.read", "objects.write", "models.invoke", "messages.send"]
  }
}
```

**You get:**
- `{"trigger_id": "daily-recap", "change": "installed"}`.
- At each slot, Cardea admits one agent run with `request_id` and `idempotency_context` set to `daily-recap.<slot>`, and `slot_time` in the trigger's timezone. If `messages.send` declares `idempotency_scope`, a retried or duplicate run for the same slot cannot send twice ([ADR-024](decisions/024-time-triggers.md), [ADR-029](decisions/029-supervisor-schedules-expectations-and-run-evidence.md)).

## 3b. An agent run started by a signed event

The host owner adds an event trigger to the provisioning document's `triggers` (event triggers are host-owned; `PUT /v0.2/triggers` refuses them). The secret file is private to the kernel account and holds one Standard Webhooks secret per line, such as `whsec_` followed by 32 random bytes in base64:

```json
{
  "trigger_id": "issue-triage",
  "supervisor_id": "supervisor-1",
  "event": {
    "source": "https://tracker.example.invalid/projects/demo",
    "types": ["com.example.issue.opened"],
    "filters": [{"prefix": {"subject": "issues/"}}],
    "secret_file": "/etc/cardea/event-secrets/issue-triage"
  },
  "template_kind": "agent-run",
  "template": {
    "agent_id": "agent-1",
    "namespace": "team",
    "objective": "Triage a new issue",
    "instructions": "Read the issue in the event and post a triage note to the team channel.",
    "operations": ["messages.send"],
    "expect": [{"operation": "messages.send", "min_calls": 1, "max_calls": 1}],
    "grants": ["objects.read", "objects.write", "models.invoke", "messages.send"]
  }
}
```

The sender posts a CloudEvents 1.0 event in structured JSON mode to `POST /v0.2/events/issue-triage`, with `Content-Type: application/cloudevents+json` and the Standard Webhooks headers `webhook-id`, `webhook-timestamp` and `webhook-signature` (no bearer credential):

```json
{
  "specversion": "1.0",
  "id": "evt-1001",
  "source": "https://tracker.example.invalid/projects/demo",
  "type": "com.example.issue.opened",
  "subject": "issues/42",
  "datacontenttype": "application/json",
  "data": {"title": "Login page is slow", "labels": ["performance"]}
}
```

Any Standard Webhooks library signs it. In Python, with the exact body bytes you send:

```python
from datetime import UTC, datetime
from standardwebhooks.webhooks import Webhook

signature = Webhook(secret).sign("msg-1", datetime.now(UTC), body.decode())
```

**You get:**
- `202 {"outcome": "admitted", "task_id": "task-…"}`. The run's `request_id` and `idempotency_context` are `issue-triage.e<15 hex digits>`, derived from the event's `source` and `id`. The prompt carries the event as one `<event>` block that is stated to be untrusted data ([ADR-035](decisions/035-event-triggers.md)).
- The sender retries (new `webhook-id`, same event): `202 {"outcome": "duplicate"}` with the same task, also after a restart.
- An event of another type or subject: `202 {"outcome": "ignored"}`, and nothing runs.
- A bad or stale signature is `401 invalid_signature`. A body over `event_triggers.max_event_bytes` is `413 event_too_large`. A refusal by the supervisor's live ceiling (for example `403` after `messages.send` is revoked) is recorded and leaves the event open, so a later retry can still start it.
- `GET /v0.2/triggers` lists the trigger's recent `deliveries`.

## 4. An effect with idempotency and reconciliation

The operation's descriptor declares which arguments identify the effect, and how to observe it afterwards:

```json
{"cardea": {"version": 1, "effect": "effect", "handler": "acme.messages.send",
            "idempotency_scope": ["/channel", "/subject"],
            "reconciler": "acme.messages.find-sent"}}
```

`POST /v0.2/operation-tasks` with `"operation": "messages.send"` and `"idempotency_context": "weekly-report.2026-W43"`.

**You get:**
- **First call:** the handler runs with `context.effect_key` (use it as the provider's idempotency key or `Message-ID`).
- **A second task in the same context with the same `/channel` and `/subject`:** a receipt marked `deduplicated` with the first output. Nothing is sent.
- **A crash mid-send:** the call becomes `outcome_unknown`, and further attempts in that scope are refused with `effect_in_doubt`.
- **Reconciliation:** `POST /v0.2/tasks/{task_id}/operations/{operation_id}/reconcile` (or the 30 s loop) calls the reconciler. It settles the call `succeeded` (it was sent) or `failed` with `effect_not_applied`, after which the scope is free again ([ADR-026](decisions/026-effect-idempotency-and-reconciliation.md)).

## 4b. An effect that waits for approval

Single-operation tasks only, for now ([ADR-036](decisions/036-approval-waits.md)). The descriptor says when a call needs approval in addition to authority:

```json
{"version": 1, "effect": "effect", "handler": "acme.payments.send",
 "approval": {"rules": [{"rule_id": "large-payments", "level": "conditional",
                         "when": "args.amount > 500",
                         "reason": "Payments above 500 need finance approval"}]}}
```

A host rule in the provisioning document (`"approvals": {"entries": [{"namespace", "operation", "rules"}]}`) replaces this default for one namespace. Approvers hold the Casbin `approve` mode: a permission with `"approve": true` (and `"allow": false` for an approver who may not pay), plus a matching `platform` row with `"approve": true`.

`POST /v0.2/operation-tasks` with `"operation": "payments.send"` and `"amount": 900`.

**You get:**
- **The task waits:** `GET /v0.2/tasks/{id}` shows `"state": "waiting"` and `"waiting_for": {"approval": "req-..."}`, and the journal has `approval.requested` (identifiers and digests, never arguments).
- **The approver reads the frozen intent** with `GET /v0.2/approvals/req-...` (or lists `GET /v0.2/approvals?namespace=finance`) and decides, echoing its `intent_digest`:

```json
{"decision_id": "finance-1042", "decision": "approve",
 "intent_digest": "<intent_digest from the request>", "reason": "Invoice checked"}
```

- **Approve:** the stored arguments run once as operation `apr-01`; the receipt's `arguments.context.approval` names the approver, decision, time and argument hash.
- **Reject:** the task fails with `approval_rejected`. If the approver, the supervisor's ceiling or the operation version changed first, the request becomes `void` and the task fails with `approval_void`. Nothing runs in either case.
- **Retrying** the same `decision_id` returns the recorded decision; a second approver gets `409 approval_closed` with the current `state`. The requesting agent and the kernel runtime get `403 self_approval`.

## 5. A confined research run

The host owner installs a read operation whose executor is a confined worker under a `public_web` profile: a memory and CPU cap, and egress only through the filtering proxy ([ADR-028](decisions/028-configurable-worker-profiles.md)):

```json
{"cardea": {"version": 1, "effect": "read",
            "executor": {"kind": "confined", "profile": "browser", "worker": "pages-fetch"},
            "timeout_seconds": 60}}
```

`POST /v0.2/agent-runs`:

```json
{
  "request_id": "research-1", "agent_id": "agent-1", "namespace": "team",
  "objective": "Background research",
  "instructions": "Read the three most relevant public pages on the topic and summarise them with links.",
  "operations": ["pages.fetch"],
  "grants": ["objects.read", "objects.write", "models.invoke", "pages.fetch"],
  "max_tool_calls": 10
}
```

**You get:** every page fetch runs in its own sandboxed process. Any of these is a failed call, and the run continues:
- a worker killed at its memory cap (`worker_exit`);
- a busy profile (`executor_busy`, retryable);
- a fetch outside public addresses (refused by the proxy).

## 6. The same run on three harnesses and models

With this registry installed (`/etc/cardea-host-harnesses.json`, root-owned):

```json
{
  "default": "claude",
  "harnesses": [
    {"id": "claude", "kind": "claude-agent-sdk",
     "package": {"name": "claude-agent-sdk", "version": "0.2.163"},
     "credential": {"file": "/etc/cardea/credentials/anthropic", "kind": "api_key"},
     "default_model": "claude-sonnet-4-5",
     "models": {"claude-sonnet-4-5": {}}},
    {"id": "openrouter", "kind": "opencode",
     "package": {"name": "opencode-ai", "version": "1.18.35",
                 "binary": "/opt/cardea/opencode/opencode", "sha256": "<from packaging/fetch_opencode.py>"},
     "provider": {"base_url": "https://openrouter.ai/api/v1"},
     "credential": {"file": "/etc/cardea/credentials/openrouter"},
     "default_model": "z-ai/glm-4.6",
     "models": {"z-ai/glm-4.6": {"price": {"input_usd_per_mtok": 0.6, "output_usd_per_mtok": 2.2}}}},
    {"id": "local", "kind": "opencode",
     "package": {"name": "opencode-ai", "version": "1.18.35",
                 "binary": "/opt/cardea/opencode/opencode", "sha256": "<same>"},
     "provider": {"base_url": "http://127.0.0.1:11434/v1"},
     "default_model": "qwen3:8b",
     "models": {"qwen3:8b": {"price": {"input_usd_per_mtok": 0, "output_usd_per_mtok": 0}}}}
  ]
}
```

The prices are examples; use your provider's. A Claude Agent SDK model may also name the `effort` it runs at (`low`, `medium`, `high`, `xhigh` or `max`; `agent_session.effort` does the same for the single configured model); without one the model's own default applies, and defaults differ between models. Then submit the request from use case 2 three times, changing only the selection and its grant:

| Run | Added fields | Added grant |
|---|---|---|
| Claude via Anthropic | `"harness": "claude"` | `harness:claude` |
| GLM via OpenRouter | `"harness": "openrouter", "model": "z-ai/glm-4.6"` | `harness:openrouter` |
| Local model via Ollama | `"harness": "local", "model": "qwen3:8b"` | `harness:local` |

**You get:** the same receipts, expectations and evidence for all three. Each run's `output` records its `harness`, `model`, `turns` and `cost_usd`.
- For Claude, the cost is the SDK's reported figure.
- For OpenCode, it is metered by Cardea from tokens and the registry price, and OpenCode's own estimate is kept in `usage`.
- On OpenCode, Cardea kills the harness at `max_turns` or `max_cost_usd`.

Errors:
- A harness that is not installed is `422 harness_not_installed`.
- A model it does not allow is `422 model_not_allowed`.
- A missing grant is `403 harness_not_granted`.

## 7. A group of agents from one manifest

An agent group ([ADR-034](decisions/034-agent-groups-and-shared-records.md), slice 4) is a set of agent principals that a supervisor declares in one document. Each pool's members share delegated grants, a run template and time triggers. The supervisor needs `groups.manage` in the namespace, and it must be able to delegate every pool grant. Send the manifest with `PUT /v0.2/groups/desk`, and add `?dry_run=true` to see the plan without changing anything:

```json
{
  "apiVersion": "cardea/v1alpha1",
  "kind": "AgentGroup",
  "metadata": {"name": "desk", "namespace": "team"},
  "spec": {
    "supervisor": "sup-1",
    "pools": [
      {"name": "analyst", "replicas": 2,
       "grants": ["objects.read", "objects.write", "models.invoke", "listings.search"],
       "run": {"instructions": "Review new listings and record what changed.",
               "operations": ["listings.search"],
               "bounds": {"max_cost_usd": 0.5, "attempts": 2, "timeout_seconds": 600}},
       "triggers": [{"schedule": {"cron": "0 9 * * 1-5", "timezone": "UTC", "misfire": "skip"}}]}
    ]
  }
}
```

A pool's `grants` are its runs' complete grants, and nothing is added. An agent run needs `objects.read`, `objects.write`, `models.invoke` and a grant for every exposed or context operation (for `records.*`, the record grants of use case 8).

**You get:** two principals, `desk.analyst.0` and `desk.analyst.1`. They are bound to the kernel's runtime and have no external identity. Each has one trigger, `desk.analyst.<n>.t0`. Every slot runs full admission under the supervisor's live ceiling. A member runs one task at a time: a slot that arrives while its previous run is unfinished is recorded as `coalesced`. `GET /v0.2/groups/desk?namespace=team` returns the manifest with `status.members`.

To restructure the group, change the manifest and apply it again. For example, set `replicas` to 3 or pick another `model`; no code change is needed. Scaling down, removing a pool (or renaming one) and `DELETE /v0.2/groups/desk?namespace=team` drain members: a draining member takes no new slots, claims or pool mail, its current run may finish until the pool's `drain_timeout_seconds` (then it is cancelled), and then its claims are released, its mail goes to its pool and its principal is disabled. `status.observedGeneration` catches up when nothing drains. Pools may also set `spend` and `expect_window`, and wake on kernel journal events (use case 9).

To see the group at a glance, `GET /v0.2/groups/desk/overview?namespace=team` returns one read snapshot (ADR-034's team overview amendment). It lists:
- each pool's members, with their active and last runs and the claims they hold;
- each listed collection's counts by state and its claimed records;
- mailbox counts per address;
- open approvals;
- spend for the current window, and the last windowed expectations;
- the latest journal events.

Every list is bounded, with `truncated`. Its rights are those of `GET /v0.2/groups/{name}`.

## 7b. Two whole teams from configuration

[`examples/teams`](../examples/teams/README.md) holds ADR-034's two worked examples as files: a software team with a review gate, and a trading desk whose orders need a human approver, survive a crash without a second placement and are filled by a signed broker webhook. Their operations come from the fake reference package [`cardea-reference-ops`](../packages/cardea-reference-ops/README.md). Run `make teams` to watch both on a throwaway kernel.

## 8. A shared collection of records

A supervisor holding `groups.manage` in the namespace defines a collection ([ADR-034](decisions/034-agent-groups-and-shared-records.md), slice 1). `PUT /v0.2/collections/work` (add `?dry_run=true` to see the plan without applying it):

```json
{
  "apiVersion": "cardea/v1alpha1",
  "kind": "Collection",
  "metadata": {"name": "work", "namespace": "team"},
  "spec": {
    "supervisor": "supervisor-1",
    "schema": {"type": "object", "required": ["title"],
               "properties": {"title": {"type": "string"}, "body": {"type": "string"}}},
    "max_record_bytes": 16384,
    "guards": {"update": "record.created_by == caller.id"},
    "claims": {"lease_seconds": 14400, "max_per_holder": 1, "max_followups": 6,
               "standalone": true}
  }
}
```

Agents then use the built-in operations `records.create`, `records.get`, `records.query` and `records.update`, as tools of an agent run or as operation tasks. Each call needs the grant `record:<collection>/<action>` (`create`, `read` or `update`); the operation name itself is not a grant. `POST /v0.2/operation-tasks`:

```json
{
  "request_id": "file-1",
  "agent_id": "agent-1",
  "namespace": "team",
  "objective": "File one work item",
  "operation": "records.create",
  "arguments": {"collection": "work", "client_key": "triage-2026-11-09-1",
                "data": {"title": "Flaky login test"}, "labels": ["triage"]},
  "grants": ["objects.read", "objects.write", "record:work/create"]
}
```

and later, from version 1 of the record:

```json
{
  "request_id": "edit-1",
  "agent_id": "agent-1",
  "namespace": "team",
  "objective": "Add detail to the item",
  "operation": "records.update",
  "arguments": {"collection": "work", "record_id": "rec-00000000000000000000000000000001",
                "expected_version": 1, "data": {"title": "Flaky login test", "body": "Fails 1 in 20"}},
  "grants": ["objects.read", "objects.write", "record:work/update"]
}
```

**You get:**
- `PUT` returns the document with `metadata.generation`, `status.observedGeneration` and `plan.change` (`created`, `updated` or `unchanged`).
- `records.create` outputs `{"record": {...}}` with `record_id`, `version: 1` and `created_by: "agent-1"`. Repeating it in the same idempotency context with the same `client_key` returns the same record (`deduplicated`).
- `records.update` with a stale `expected_version` fails with `version_conflict`. Data that does not match the schema fails with `record_invalid`, and a guard that is false or cannot be evaluated fails with `guard_refused`. A call without the record grant fails with `task_grant_denied`, or `authority_denied` once the supervisor's own grant is revoked.
- `GET /v0.2/collections/work/records/{record_id}/events?namespace=team` lists the record's append-only history: actor, task, receipt, old and new values.

**Claims** ([ADR-034](decisions/034-agent-groups-and-shared-records.md) slice 2). With `claims` set, an agent holding `record:work/claim` takes a record with `records.claim {"collection": "work", "record_id": …}`:
- Exactly one of several concurrent claims wins; the others get `record_claimed`. A holder may hold `max_per_holder` records (`claim_limit` beyond that).
- The output's `claim` carries `claim_epoch`, `lease_expires_at` and `idempotency_context` (`<record_id>.<epoch>`). Use that context for effects taken for the record, so a later holder of the same record cannot repeat them.
- The claim belongs to the agent principal, not to one run. Each attempt of its runs keeps the lease past that attempt, a successful run that worked on the item (wrote it, or made a call with an effect outside mail and records) renews it to the full `lease_seconds`, and claiming again renews it. Runs that only read mail and the board, and failed runs, renew nothing.
- While a record is held, `records.update` needs the holder's current `claim_epoch`: the holder without it, or a stale holder, gets `claim_lost`, and anyone else gets `record_claimed`. Set `"fence_writes": false` in `claims` to opt out. `records.release` with `claim_epoch` gives the record back.
- When the lease runs out, the next minute tick releases the record with a new epoch. A group member that holds a record but has no run in progress gets a follow-up run from its first trigger once less than half the lease is left, at most `max_followups` per epoch. If its claim then lapses, the supervisor gets a message.
- `records.claimed {"collection": "work"}` lists the caller's live claims; it also works as a context operation.

**State machines** ([ADR-034](decisions/034-agent-groups-and-shared-records.md) slice 3). Add `states`, `initial`, `terminal` and `transitions` to the spec, for example `{"name": "submit", "from": ["in_progress"], "to": "in_review", "claim": "holder", "requires_receipt": {"operation": "vcs.open_change", "in": "same_task"}}`. Then:
- `records.transition {"collection": "work", "record_id": …, "transition": "submit", "claim_epoch": 1}` needs the grant `record:work/submit`, a record in a `from` state, a passing `guard` (CEL over `record`, `args` and `caller`), the claim effect (`acquire`, `holder` or `release`) and, here, a `vcs.open_change` call for this record earlier in the same run.
- Refusals: `transition_not_allowed`, `guard_refused`, `claim_lost`, `record_claimed`, `receipt_required`, `receipt_invalid`.
- A transition with `approval` waits for an approver holding `approve` on `record:work/<transition>` (a single-operation task waits; in an agent run the call is held and the run waits, ADR-036 slice 4).
- To remove a state that records occupy, add `"migrate": [{"from": "old", "to": "new"}]`.
- The ADR's two worked examples run end to end in `apps/api/tests/service/test_worked_examples.py`. They are also files you can apply, in [`examples/teams`](../examples/teams/README.md) (`make teams`).

## 9. A pool that wakes on mail, reads its context and stays within budget

The same pool, with the rest of [ADR-034](decisions/034-agent-groups-and-shared-records.md): mail (slice 5), context sources and budgets (slice 6), journal triggers (slice 7), spend and windowed expectations (slice 9, with the ADR-029 amendment's `any_of` and `match`). It is the `dev` pool of [`examples/teams/software-team`](../examples/teams/software-team/group.json), where `vcs.open_change` is a fake from [`cardea-reference-ops`](../packages/cardea-reference-ops/README.md).

```json
{"name": "dev", "replicas": 3,
 "grants": ["objects.read", "objects.write", "models.invoke", "record:work/read",
            "record:work/start", "record:work/submit", "mailbox.send", "mailbox.inbox",
            "mail:eng-team.lead", "runs.recent", "vcs.open_change"],
 "spend": {"usd": 10, "window": "day"},
 "run": {"instructions": "Take ready work, implement it and submit it for review.",
         "operations": ["records.transition", "mailbox.send", "vcs.open_change"],
         "context": [{"operation": "mailbox.inbox"},
                     {"operation": "records.claimed", "arguments": {"collection": "work"}},
                     {"operation": "runs.recent", "arguments": {"limit": 3}, "max_bytes": 2048}],
         "context_max_bytes": 16384,
         "expect": [{"any_of": [{"operation": "vcs.open_change"},
                                {"operation": "mailbox.send", "match": {"/to/pool": "eng-team.lead"}}]}],
         "bounds": {"max_cost_usd": 0.5, "attempts": 2, "timeout_seconds": 600}},
 "triggers": [{"event": {"types": ["cardea.mailbox.sent"], "subjects": ["$member", "$pool"]}}],
 "expect_window": [{"operation": "records.transition", "transition": "submit", "min": 1, "window": "day"}]}
```

**You get:**
- **Mail.** A member sends with `mailbox.send` only to addresses it holds `mail:<address>` for. Its next runs receive mail as the `mailbox.inbox` block. Mail is consumed when a run succeeds and redelivered when one fails; after `max_deliveries` it is dead-lettered with a notice to the sender and the supervisor. A supervisor uses `POST /v0.2/mailbox` and `GET /v0.2/mailbox`.
- **Waking on events.** Mail to a member or its pool wakes that member within about a minute. Events that a member's own actions caused never wake it, and while its run is unfinished further events coalesce.
- **Context.** Context blocks come from one read snapshot and fit their budgets. The inbox and the member's claims are filled first and never dropped entirely. Lists drop their oldest entries and say how many in `truncated`; other output that does not fit is replaced by a size note.
- **Spend.** Admission refuses with `429 budget_exhausted` when the pool's daily account would be exceeded.
- **Expectations.** The run succeeds only if it opened a change or mailed the lead. The day's window mails the supervisor when no item was submitted.
- **Overview.** `GET /v0.2/groups/eng-team/overview?namespace=eng` shows pools and members, collections, mail, open approvals, spend and recent journal events in one read snapshot, with its journal cursor.

## 10. A coding session and the content gate

[ADR-037](decisions/037-coding-and-vcs-operations.md) is a proposal, except two parts, which are implemented with portable tests only.

- **The coding session.** `code.session` (package `packages/cardea-coding-ops`) runs a headless coding agent (Claude Code, with the repository's own settings, hooks and MCP servers turned off) and the repository's gates in a confined worker. It returns the change as a stored artifact and the gate results in its receipt. It runs under the ADR-023 amendment: a confined call may last up to its profile's wall time, with a heartbeat lease.
- **The content gate.** It checks what may leave the host. Operations that send to a repository host call it before any network request. The host owner configures it in the service configuration:

```json
{"content_gate": {"gitleaks_binary": "/usr/local/lib/cardea/gitleaks",
                  "gitleaks_sha256": "<from packaging/fetch_gitleaks.py>",
                  "denylist_file": "/etc/cardea/content-denylist", "notify_supervisor": true}}
```

**You get:**
- A call whose diff or text matches a Gitleaks rule or a denylist term fails with `content_refused`, naming the rule and the location only. Nothing is sent, and the supervisor gets kernel mail.
- The refused content is redacted from the receipt and the task's stored request; their digests are kept.
- Without a working gate, every such call fails with `content_gate_unavailable`.

Every error code the API can return, and every failure code a receipt or task can record, is listed in [error codes](error-codes.md).
