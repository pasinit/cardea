# ADR-047: Bring-your-own MCP servers (slice a of "Sellable 4")

- **Date / owner:** 2026-12-15; operations-package maintainers.
- **Status:** slice (a) implemented, portable tests only. Slices 4b (HTTP API tool from a spec) and 4c (kernel-held credential reference) are separate work items.
- **Requirement:** a team registers its own MCP server (stdio or streamable HTTP) by host-file configuration only; each tool call is grant-checked, sandboxed, receipted and exactly-once for effects; egress is limited to the declared endpoint.

## Standards and reuse

MCP ([specification](https://modelcontextprotocol.io)) is the protocol; the call uses the `mcp` SDK client the kernel already depends on (stdio and streamable-HTTP transports). Nothing else is built except the host file and one handler. A per-server operation was rejected: the operation set would change with the host file and every descriptor digest with it. One installed operation, `mcp.call`, names a registered alias and a tool.

## Decision

1. **`mcp.call`** (`packages/cardea-mcp-ops`): in-process (ADR-023), `effect`, `idempotency_scope` `["/server", "/tool", "/arguments", "/client_key"]`. Output: `server`, `tool`, `is_error`, `text` (bounded), optional `structured`, `truncated`. The result is untrusted data.
2. **Host file** `CARDEA_MCP_CONFIG` (default `/etc/cardea/mcp.json`, private): per alias `transport` (`stdio` with an absolute `command`, or `http` with an `https` or loopback `url`), `tools` allow-list, `roles` (`<group>.<pool>`), `credential` (a **name only**; 4c resolves it in the kernel), `timeout_seconds`, `max_output_bytes`, `memory_mb`. The file has no field for a secret: no `env`, no headers, no credentials in a URL.
3. **Checks per call, in order:** the kernel's live grant for `mcp.call` (every call, ADR-023); the role listed for the server (`server_not_allowed`); the tool on the allow-list (`tool_not_allowed`); then the call.
4. **Confinement.**
   - HTTP: only the declared URL is contacted; the SDK follows a redirect only on the endpoint's origin. No credential is sent in this slice.
   - stdio: the server runs with an empty environment (the SDK adds only a few safe variables such as `PATH`), in a fresh scratch directory removed afterwards, under resource limits (CPU, address space, files, file size, no core) set before `exec`, and is closed when the call ends.
5. **Errors** carry a class name only. A call that fails after it started leaves the effect `outcome_unknown` (no reconciler exists for an arbitrary server).

## Not done (gaps)

- **stdio network isolation.** The server process is not in a network namespace: a stdio server can open connections. Moving it into a confined executor (ADR-028) with a profile that has no route is the follow-up; until then a stdio server is host-owner code, trusted as the host file's author trusts it. HTTP egress is limited because the client only connects to the declared URL.
- **Credential injection** (4c) and the **API-tool spec** (4b).
- Verified only against a fixture server on loopback.

## Slice c: kernel-held credentials (2026-12-15)

A host-file server's `credential` is a name. The host owner binds a kernel secret to the purpose `tool:<name>` in the credential configuration (ADR-043 selectors: agent, pool, group, supervisor, namespace, default). On each call the kernel resolves the binding for the caller's own identity (the task's, never an argument), reads the secret file and hands the value to the handler through `OperationContext.read_tool_credential`. The handler injects it as an `Authorization: Bearer` header (http) or the `CARDEA_CREDENTIAL` variable (stdio) and nowhere else. The value is scrubbed from the server's text and structured output, is absent from errors and the receipt, and a server that names a credential with no binding is refused (`credential_unavailable`) before it is contacted.
