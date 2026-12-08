# ADR-043: Per-Principal Credential Bindings and the Model Proxy

- **Date / owner / milestones:** 2026-12-08; service, runtime and host-execution maintainers. Generalises the per-pool repository tokens of [ADR-037](037-coding-and-vcs-operations.md) (`pools`, `review_pools`) and the per-harness model credential of [ADR-033](033-pluggable-agent-harnesses.md); amends the `session` profile of [ADR-028](028-configurable-worker-profiles.md) and the workspace of [ADR-042](042-trust-at-the-workspace-boundary.md). Restores a kernel-side model budget, which [ADR-032](032-remove-incident-agent-tasks.md) removed with the OpenRouter broker.
- **Status:** selected. Implementation and verification are tracked in [Implementation status](#implementation-status).
- **Affected components:** [identity and capabilities](../components/identity-capabilities.md), [agent runtime](../components/agent-runtime.md), [installed host operations](../components/installed-host-operations.md).

## Requirement

Agents owned by different people and teams must be able to use different keys: one owner's model subscription, another team's API key, a reviewer's repository token rather than the author's. Today the key a call uses is picked in three unrelated ways:
- **Repository host:** by the caller's pool, from a map inside the `vcs` worker's configuration.
- **Model:** one credential per harness entry, held by the worker profile.
- **Email:** one transport key for the whole host.

Nothing lets an owner (the supervisor a task is bound to) bring their own key. Worse, the model key sits in the environment of a Claude Code session that has `Bash` (a workspace run, or `code.session`), and in a file it can read (`/run/cardea/credential`). Any prompt injection in a page or file the agent reads can print it.

The rule: **agents get grants, never keys.**

1. **Bindings.** The host owner names secrets (files outside worker reach) and binds them to purposes per principal: an agent, a pool, a group, a supervisor (the owner a task is bound to), a namespace, or a default. For one call, the most specific binding wins, in that order. The kernel resolves it from identity it already knows (the task's agent, its group and pool from the member table, its supervisor binding), never from the call's arguments.
2. **Purposes.**
   - `model:anthropic`: the key the model proxy adds;
   - `vcs` and `vcs:review`: the repository-host token for author and review calls;
   - `email`: the transport key;
   - `http:<upstream>`: the key for a host-owner-configured HTTP API.
3. **The agent never holds a key.** No key is in a session's environment, files, arguments, outputs, receipts, prompts, command records or logs.
4. **Model proxy.** A session reaches the model only through the kernel: the proxy authenticates the attempt, checks the run's live authority and remaining budget, adds the bound key, streams the response through unchanged, and records each call's tokens and cost. When the run's budget is spent, the next call is refused.
5. **HTTP egress with injection.** An agent may call a configured HTTP API without a key. The kernel checks the grant `http:<upstream>` live on every request, checks method and path against the upstream's rules, adds the bound key, and records the call. These calls are recorded and authority-checked, not reconciled: an effect that needs idempotency and reconciliation belongs in an installed operation.
6. **Fail closed.** A purpose with no applicable binding refuses the call (`credential_unbound`) unless the purpose's existing configuration still chooses (compatibility, below).
7. **Sharing is a grant change.** Another team uses a key by being granted the operation, harness or upstream; the key is never copied. Revoking access is a grant change; rotating a key changes one file.

**Trust boundary.** Bindings and secrets are host-owner configuration, outside worker reach. Kernel and installed-operation workers read secrets; sessions never do. The authority ceiling is unchanged: a binding chooses which key pays for a call the caller is already allowed to make, and never grants anything.

**Recovery.** Proxy calls are not effects in the ADR-026 sense: an interrupted model call is the harness's to retry, and its tokens may be billed by the provider without being recorded (bounded overshoot, as ADR-016 documented). Spend recorded before a crash stays.

**Acceptance tests.**
1. Two agents in different pools, bound to different model secrets, each reach the (fake) model with their own key; an agent with a binding of its own beats its pool's; a task's supervisor binding applies when nothing narrower matches.
2. The session's environment, files under `/run`, its prompt, its command records and every log hold neither key; `env` in its shell shows only the attempt token and the proxy URL.
3. The proxy refuses a request without the attempt's token, after the attempt's lease ended, and after the run's budget is spent; refused requests send nothing upstream.
4. Streamed responses arrive unchanged; the recorded input, output and cache tokens match the response's `usage`; cost follows the configured price.
5. `vcs.review` uses the `vcs:review` binding and `vcs.push_branch` the `vcs` binding for the same pool; without a kernel binding, the `vcs` package's own `pools` choose as before.
6. An `http:<upstream>` request without the grant is refused before any upstream connection; with it, the upstream sees the bound key and the response carries none.
7. No binding for a purpose without a fallback refuses with `credential_unbound`.

## Candidates and primary evidence

Checked 2026-12-08. See [Fit evidence](#fit-evidence) for what was run.

| Need | Candidate | Fit |
|---|---|---|
| Model gateway | [LiteLLM proxy](https://github.com/BerriAI/litellm) (MIT core; enterprise features under a separate licence) | Virtual keys with per-key budgets and spend tracking, and an Anthropic `/v1/messages` pass-through. Its key management and budgets need its own Postgres database and its own key store, which would hold a second copy of Cardea's identities and budgets. **Not selected**: it duplicates the kernel's ceiling and spend accounts and adds Postgres to a small host (ADR-030). Not fit-tested. |
| Model and HTTP gateway | [agentgateway](https://github.com/agentgateway/agentgateway) (Apache-2.0, Linux Foundation) | An LLM, MCP and A2A gateway with backend authentication and external authorization. Using it means a second daemon whose every request calls back to the kernel for the live ceiling and budget, and whose cost records come back to the kernel's spend accounts. **Not selected** for this slice; it is the first candidate if Cardea ever fronts many upstreams. Not fit-tested. |
| HTTP gateway | [Envoy](https://www.envoyproxy.io/) with [`ext_authz`](https://www.envoyproxy.io/docs/envoy/latest/configuration/http/http_filters/ext_authz_filter) and the [credential injector](https://www.envoyproxy.io/docs/envoy/latest/configuration/http/http_filters/credential_injector_filter) filter (Apache-2.0, CNCF) | Live authorization by callout and header injection from a secret. Reading token usage out of streamed responses needs a Lua or Wasm filter. **Not selected**: the same callout-per-request shape as agentgateway, plus custom response parsing, plus a large daemon. Not fit-tested. |
| Key in the session | Claude Code's [`apiKeyHelper`](https://docs.claude.com/en/docs/claude-code/settings) and `ANTHROPIC_API_KEY` / `CLAUDE_CODE_OAUTH_TOKEN` | The helper prints a key that the CLI then holds in the sandbox. **Rejected** by requirement 3. |
| Gateway contract | Claude Code's [LLM gateway configuration](https://docs.claude.com/en/docs/claude-code/llm-gateway): `ANTHROPIC_BASE_URL` plus `ANTHROPIC_AUTH_TOKEN` (sent as `Authorization: Bearer`) | **Adopted.** The CLI and the Agent SDK speak to any base URL that serves the Messages API. The attempt token is already a bearer token on the tool endpoint. |
| Short-lived repository tokens | [GitHub App installation tokens](https://docs.github.com/en/apps/creating-github-apps/authenticating-with-a-github-app/generating-an-installation-access-token-for-a-github-app) (repository- and permission-scoped, one hour) | **Unchanged**: ADR-037's documented upgrade. A binding may later name a minter instead of a file. |
| Token exchange | [OAuth 2.0 Token Exchange, RFC 8693](https://www.rfc-editor.org/rfc/rfc8693) | **Not needed now**: no upstream here accepts a delegated token. Revisit with an upstream that does. |
| Secret storage | [OpenBao](https://openbao.org/) (MPL-2.0), HashiCorp Vault (BSL since 2023) | **Not selected**: a server for a handful of files. Host-owner files read with `private_file` (owner-only, no symlinks) stay the store; a binding names a file. |

## Decision

1. **Configuration.** `ServiceConfig.credentials`:
   ```yaml
   credentials:
     secrets:
       owner-a-claude: {file: /etc/cardea/credentials/owner-a-claude, kind: oauth_token}
       team-api:       {file: /etc/cardea/credentials/team-api,       kind: api_key}
       gh-reviewer:    {name: github-reviewer}   # a worker-profile credential, by name only
     bindings:
       - {purpose: "model:anthropic", supervisor: "owner-a",       secret: owner-a-claude}
       - {purpose: "model:anthropic", pool: "cardea.dev",          secret: team-api}
       - {purpose: "vcs:review",      group: "cardea",             secret: gh-reviewer}
       - {purpose: "model:anthropic", default: true,               secret: team-api}
   ```
   A binding has exactly one selector. `secrets` of kind `name` point at a credential a worker profile loads (`$CARDEA_CREDENTIALS/<name>`): the kernel never reads those, and passes only the name. Validation at start: every file passes `private_file`; every binding names a known secret; selectors are well-formed.
2. **Resolution** (`credentials.resolve(purpose, task)`): agent, then pool, then group, then supervisor, then namespace, then default; the first match wins. Identity comes from the task binding and the member table. The result is a secret name; reading it is a separate step that only the proxy, in-process handlers and workers do.
3. **Model proxy on the tool endpoint.** The per-attempt endpoint gains `POST /v1/messages` and `POST /v1/messages/count_tokens`.
   - Authentication is the attempt's bearer token, checked against the live lease.
   - Before forwarding: the `models.invoke` right and the harness grant under the live ceiling (the checks dispatch already makes), and the run's remaining budget (its `max_cost_usd` minus spend recorded for the task).
   - Forwarding: the request body and the `anthropic-version` and `anthropic-beta` headers go to the configured upstream (default `https://api.anthropic.com`) with the bound key: `x-api-key` for an API key; `Authorization: Bearer` plus the `oauth` beta flag for an OAuth token. The response streams back unchanged.
   - Metering: the proxy reads `usage` from the JSON response, or from the `message_start` and `message_delta` server-sent events, and records a `model_calls` row (task, attempt, model, input, output, cache-read and cache-write tokens, cost, status, duration) in a new table. Cost uses a configured price table per model; an unpriced model records tokens and no cost and is refused when the run has a budget.
   - Refusal: a request over budget gets `403` with an Anthropic-shaped error body `{"type": "error", "error": {"type": "permission_error", "message": "cardea: run budget exhausted"}}`, so the harness stops rather than retrying.
   - Settlement: an attempt's cost is the sum of its `model_calls` when the proxy was used, replacing the harness-reported figure.
4. **Sessions use the proxy.** Claude Agent SDK sessions (in-process and confined) get `ANTHROPIC_BASE_URL=<endpoint>` and `ANTHROPIC_AUTH_TOKEN=<attempt token>`, and no `ANTHROPIC_API_KEY`, `CLAUDE_CODE_OAUTH_TOKEN` or `CARDEA_CREDENTIAL`. The `session` and `workspace` profiles stop loading the model credential, and their egress loses `api.anthropic.com`: the model is reached through the endpoint only. A harness entry with a `credential` keeps working as before (compatibility); the team kit moves to bindings. OpenCode and `code.session` keep their current model credential path in this slice (see [Limits](#limits)).
5. **Operation credentials by binding.** The kernel puts the resolved secret name for the operation's declared purpose into `OperationContext.credential`. A descriptor declares its purpose (`credential: "vcs"`); `vcs.review` and review-mode calls ask for `vcs:review` first, then `vcs`. The `vcs` worker reads `$CARDEA_CREDENTIALS/<name>` and refuses a name its profile did not load (`credential_unavailable`). With no kernel binding for the purpose, `context.credential` is empty and the package's own `pools` and `review_pools` choose, unchanged. The in-process email handler takes its key the same way, from a `file` secret.
6. **HTTP egress.** `ServiceConfig.egress.upstreams` names upstreams: `base_url` (HTTPS), `purpose` (`http:<name>`), the header to set (`Authorization: Bearer {secret}` by default), allowed methods and path prefixes, a request-body cap (1 MiB default) and a response cap (8 MiB default). The tool endpoint serves `/http/<upstream>/<path>`:
   - the grant `http:<upstream>` is checked under the live ceiling on every request;
   - method and path are checked against the upstream's rules;
   - the bound key is added, and request headers named `authorization`, `cookie` or `x-api-key` from the session are dropped;
   - each request is recorded in an `egress_calls` row (task, attempt, upstream, method, path, status, bytes, duration) with a journal event. Content is not stored.
7. **Errors.** `credential_unbound` (no binding and no fallback), `credential_unavailable` (the worker or kernel cannot read the named secret), `budget_exhausted` (proxy), `egress_denied` (grant, method or path).

## Integration

- **Authority.** Nothing new is grantable except `http:<upstream>`, a resource grant like `repo:<alias>`, checked under the live ceiling. Bindings select; grants authorize.
- **State ownership.** The kernel owns bindings (configuration), `model_calls` and `egress_calls`. Secrets stay files owned by the host owner.
- **Compatibility.**
  - Harness entries with a `credential`, the `vcs` package's `pools` and the email transport's own key keep working when no binding applies.
  - The `session` profile change (no credential, no model host) applies to profiles that opt into the proxy (`model: proxy`); the team kit opts in.
- **Spend.** Model calls through the proxy settle into the existing group and pool accounts (ADR-034 spend) with kernel-measured cost instead of harness-reported cost.
- **Export.** `model_calls` and `egress_calls` are journal events the ADR-041 exporter can carry later; this slice exports neither.
- **Dependencies.** The proxy uses `httpx`, already a dependency.

## Limits

- **OpenCode and `code.session`** still hold their model key in this slice: OpenCode's provider configuration takes a base URL and could follow; `code.session` runs Claude Code inside an installed operation's worker, not an agent-run attempt, so it has no attempt endpoint. The team kit uses workspace sessions, not `code.session`.
- **Overshoot.** A call in flight when the budget runs out completes; the overshoot is one call.
- **Prices are configuration.** The provider's invoice is the truth; the proxy's cost is an estimate from tokens.
- **Egress calls are not reconciled.** An agent that retries a `POST` through the egress route may repeat an effect. Effects that matter belong in installed operations.

## Fit evidence

Not yet run; see [Implementation status](#implementation-status). The plan: the Agent SDK and the `claude` CLI against a fake Messages API behind the proxy, checking the headers they send, streaming, and the refusal path; no real key is used.

## Implementation status

- **Selected:** this decision.
- **Implemented:** not yet.
- **Verified on Debian:** nothing.

## Revisit

- If Cardea fronts many model providers, or needs provider fallback, evaluate agentgateway or LiteLLM in front of the kernel's proxy, keeping authority and spend in the kernel.
- When the repository host is a GitHub App, a binding names a minter (per-call installation token) instead of a file.
- When an upstream accepts delegated tokens, use RFC 8693 token exchange instead of injecting a static key.
