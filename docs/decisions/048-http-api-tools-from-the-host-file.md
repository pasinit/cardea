# ADR-048: HTTP API tools from a spec in the host file (slice b of "Sellable 4")

- **Date / owner:** 2026-12-15; operations-package maintainers.
- **Status:** slice (b) implemented, tested against a mock transport. Slice 4c (kernel-held credential) is a separate item; until it lands, no credential is sent.
- **Requirement:** a team registers an HTTP API tool (endpoint, allowed operations) by configuration only; each call is grant-checked, sandboxed, receipted and exactly-once for effects; egress is limited to the declared endpoint.

## Decision

Follows ADR-047: one installed operation, `http.call` (`packages/cardea-http-ops`), in-process (ADR-023), `effect`, `idempotency_scope` `["/api", "/operation", "/path", "/query", "/body", "/client_key"]`. A per-API operation was rejected for the reason in ADR-047 (the operation set would change with the host file). A full OpenAPI importer was rejected as larger than the need: the host file lists only the operations the owner wants to expose.

1. **Host file** `CARDEA_HTTP_CONFIG` (default `/etc/cardea/http.json`, private): per API alias `base_url` (https, or http on loopback; no credentials, query or fragment), `roles` (`<group>.<pool>`), `operations` (name → `method`, `path` template with `{placeholders}`, allowed `query` names, `body` flag), `credential` (a **name only**; 4c resolves it), `timeout_seconds`, `max_output_bytes`. No field for a secret: no headers, no env.
2. **Checks per call, in order:** the kernel's live grant for `http.call`; the role (`api_not_allowed`); the operation (`operation_not_allowed`); the arguments against the operation's shape (`argument_invalid`).
3. **Egress.** The URL is `base_url` plus the operation's path; the model supplies only values. Path values are percent-encoded whole (a `/` or `?` stays inside its segment) and `.`/`..` are refused. Redirects are never followed, proxies from the environment are ignored, so only the declared host is contacted.
4. **Exactly-once.** The kernel's idempotency scope prevents a repeated call; non-GET requests also send `Idempotency-Key` (the kernel's effect key) so an API that supports it deduplicates a retry after an uncertain failure. A transport failure leaves the effect `outcome_unknown`; errors carry a class name only.
5. **Output** is bounded; the status, text and parsed JSON are untrusted data recorded in the receipt. A non-2xx status is a result (`ok: false`), not an error.

## Not done (gaps)

- Credential injection (4c).
- DNS rebinding / private-address blocking for https hosts: the host owner declares the host and is trusted to declare a public one.
- No OpenAPI import; no response schema validation.
