# ADR-044: Claims on Artifacts

- **Date / owner / milestones:** 2026-12-08; kernel and service maintainers. Extends the record claims of [ADR-034](034-agent-groups-and-shared-records.md) (decision 2.4) to artifacts, and adds a claim check at the repository gates of [ADR-037](037-coding-and-vcs-operations.md). Part of the swarm direction: a broad objective in, a swarm executes on trusted and observable primitives.
- **Status:** selected. Implementation and verification are tracked in [Implementation status](#implementation-status).
- **Affected components:** [operation broker](../components/operation-broker.md), [identity and capabilities](../components/identity-capabilities.md), the `cardea-vcs-ops` package.

## Requirement

Agents working in parallel on one repository must not build the same thing twice. Record claims (ADR-034) stop two agents from taking the same work item. They do not stop two work items from producing the same artifact: on one team host, three pull requests each built the same shared stylesheet, and a restyle went page by page across several agents. A claim must therefore be possible on the artifact itself.

1. **What can be claimed.** One key, in one of four kinds:
   - `path`: a repository-relative path in a repository alias. A trailing `/` claims the whole subtree (`apps/web/static/`); otherwise one file, which need not exist yet.
   - `branch`: a branch name in a repository alias.
   - `change`: a pull-request number in a repository alias.
   - `name`: a free name inside the caller's namespace, for an artifact that is not a path (`design-system`, `api:/v1/tasks`).
2. **Exclusive and atomic.** Two claims conflict when they name the same repository and kind and one key equals the other or lies inside its subtree (path segments, not characters: `apps/web` does not contain `apps/webhooks`). Of several concurrent conflicting claims exactly one succeeds; the rest are refused with `artifact_claimed`, naming the holder, the key it holds and when its lease ends.
3. **A principal holds it, under a lease, with a fencing token.** As for records: the holder is the calling principal, not the run; the lease ends unless renewed; each acquisition increments the claim's epoch. A holder whose claim lapsed is fenced: its later calls that depend on the claim are refused with `claim_lost`.
4. **Checked at the boundary.** A claim is coordination inside the workspace and a check where content leaves it:
   - `vcs.push_branch` refuses a change that touches a path another principal holds, and a branch another principal holds;
   - `vcs.open_change`, `vcs.comment`, `vcs.review` and `vcs.merge` refuse a branch or pull request another principal holds;
   - a repository may require claims (`claims: required` in its registry entry); then every path a pushed change touches must be inside one of the caller's own live claims (`artifact_unclaimed`).
5. **Visible.** Anyone with read authority lists the live claims that overlap a key. Every acquisition, release and expiry is a journal event, so the receipt export (ADR-041) and the team console see it.
6. **Authority.** Claiming is a granted right like any other, under the live ceiling. A repository key also needs the `repo:<alias>` grant. Releasing someone else's claim is the namespace supervisor's act, as `records.force_release` is for a collection.

**Trust boundary.** A claim is not a sandbox. An agent can still edit a claimed file in its own workspace; nothing it does there matters until it tries to push. The kernel computes nothing from the agent's own description of its change: the changed paths come from the confined `vcs` worker, which reads the bundle itself.

**Recovery.** Claims are rows in the kernel store; they survive restarts. An expired claim is released by the minute tick. A gate check uses the claims live at dispatch; a claim taken between dispatch and the push is not seen by that push (see [Limits](#limits)).

**Acceptance tests.**
1. Two concurrent claims on `apps/web/static/` and `apps/web/static/app.css` in the same repository: exactly one succeeds; the other gets `artifact_claimed` naming the winner.
2. `apps/web` and `apps/webhooks/` do not conflict; `apps/web/` and `apps/web/x.css` do.
3. A claim that expires is released by the tick with a `claim_expired` event; its old holder's push touching the path is then allowed only if it re-claims, and a call that presents the old epoch gets `claim_lost`.
4. `vcs.push_branch` with a change touching a path held by another principal is refused with `artifact_claimed` before anything is sent; the same change from the holder is pushed.
5. With `claims: required`, a change touching an unclaimed path is refused with `artifact_unclaimed`.
6. A branch held by another principal refuses `vcs.push_branch` and `vcs.open_change`.
7. Without the grant, `claims.acquire` is refused with `task_grant_denied`; without `repo:<alias>`, a repository key is refused.
8. Only the namespace's supervisor force-releases; the holder is fenced afterwards.
9. Restart: a claim taken before a kernel restart is still held after it.

## Candidates and primary evidence

Checked 2026-12-08. None of these is deployed on the small-host profile; the question is whether one can hold the claims, and otherwise which semantics to borrow.

| Candidate | What it offers | Fit |
|---|---|---|
| [Git LFS File Locking API](https://github.com/git-lfs/git-lfs/blob/v3.8.1/docs/api/locking.md) (client v3.8.1, 2026-10-22, MIT; the API is served by GitHub, GitLab, Gitea, Bitbucket Server and others) | Lock one exact path per lock; list locks by path; `POST /locks/verify` before a push returns the caller's locks (`ours`) and everyone else's (`theirs`); unlock, and forced unlock. | **Semantics borrowed, service rejected.** No subtree locks, no lease or expiry (a lock lives until unlocked), no fencing token; enforcement is the client's own push check (`git-lfs-lock(1)`), with `ref` used "only for authentication"; and the lock lives on the repository host, which the agent team does not own and which needs a credential per agent. On GitHub, locking applies to files tracked by LFS. The `ours`/`theirs` verify step is exactly the gate check we need and is reused as its shape. |
| [WebDAV locking, RFC 4918](https://www.rfc-editor.org/rfc/rfc4918#section-6) (an IETF standard; servers such as Apache `mod_dav`, WsgiDAV) | Exclusive and shared write locks; `Depth: infinity` locks a whole collection; a `Timeout` (a lease) refreshed by another `LOCK`; a lock token presented in an `If` header. A depth-infinity lock conflicts with any lock on a member. | **Semantics borrowed, protocol not adopted.** The conflict rule for subtrees and the timeout-plus-refresh lease are what requirement 2 and 3 need. Serving the repositories over WebDAV would put a second store beside the kernel's and gives no fencing: a lock token is an opaque identifier, not a number a gate can compare. |
| [Kubernetes Lease](https://kubernetes.io/docs/concepts/architecture/leases/) (`coordination.k8s.io/v1`, Kubernetes v1.37.2, Apache-2.0), [etcd leases](https://etcd.io/docs/v3.6/learning/why/) (v3.7.4, Apache-2.0), [Consul sessions](https://developer.hashicorp.com/consul/docs/automate/session) (v2.1.0, BUSL-1.1) | One named lease with a holder and a duration; Kubernetes counts `leaseTransitions`; etcd's own documentation says a lease "doesn't guarantee mutual exclusion", maps fencing to its monotonic revision and says its lock "cannot protect resources outside etcd"; Consul's `LockIndex` and session "form a sequencer", with a lock-delay after invalidation. | **Rejected for this host profile.** Each needs a cluster service the small host does not run (ADR-030), for a table the kernel already transacts. None has subtree conflicts. |
| [Fencing tokens](https://martin.kleppmann.com/2016/02/08/how-to-do-distributed-locking.html) (Kleppmann, 2016) | A lock service returns a monotonically increasing token with every grant; the storage that receives a write refuses a token older than one it has seen. | **Adopted.** It is ADR-034's `claim_epoch`; the gate is the storage that checks it. |
| Cardea record claims (ADR-034 decision 2.4, implemented) | Atomic claim in one `BEGIN IMMEDIATE`, holder = principal, lease, epoch, attempt renewal, expiry sweep, force-release by the supervisor, journal events. | **Reused.** The new claim kinds follow the same lifecycle and rules; only the key and its conflict rule are new. |

## Decision

Keep artifact claims in the kernel store, with the record-claim lifecycle of ADR-034, the subtree conflict rule and lease of RFC 4918, Kleppmann's fencing (the epoch), and Git LFS's `ours`/`theirs` verify step at the push gate. The custom scope is one table, four built-in operations, a descriptor field and a check in the `vcs` package.

1. **Table `artifact_claims`** (a new migration): `claim_id`, `namespace`, `repository` (an alias, empty for `name`), `kind`, `key`, `holder`, `epoch`, `lease_expires_at`, `created_at`, `released_at`, `release_reason`, `note`. One live row per `(repository, kind, key)`; released rows stay as history. Epochs are per `(repository, kind, key)`: re-acquiring a key after release or expiry continues its epoch.
2. **Built-in operations**, in-process like `records.*`:
   - `claims.acquire {repository?, kind, key, lease_seconds?, note?}`: atomic in one `BEGIN IMMEDIATE`. It sweeps a lapsed conflicting claim first, refuses a live conflicting one (`artifact_claimed`), refuses beyond `max_per_holder` (`claim_limit`), then inserts or renews. A holder re-acquiring its own live key renews it and keeps its epoch. Returns `{claim_id, epoch, expires_at, idempotency_context}`, the context being `<claim_id>.<epoch>`.
   - `claims.release {claim_id, epoch}`: the holder releases at its current epoch; otherwise `claim_lost`.
   - `claims.list {repository?, kind?, key?, holder?}`: live claims overlapping the key, or all live claims in the namespace, bounded and paginated.
   - `claims.force_release {claim_id, reason}`: the namespace's supervisor only; fences the holder.
3. **Keys are normalised and bounded.** Paths are POSIX, relative, without `.`/`..` segments, empty segments or a leading `/`, NFC, at most 512 bytes. Branches follow the `vcs` package's branch rule. Changes are positive integers. Names follow the namespace identifier rule.
4. **Lease and renewal.** Default 4 hours, between 5 minutes and 7 days. Re-acquiring renews. At each attempt start of the holder's run, the lease becomes at least the attempt deadline plus 120 seconds, as for records. Nothing else renews: the record claims' "progress" rule is not tied to the claimed item (it counts any successful call), so it is not reused here.
5. **Expiry and drain.** The minute tick releases expired claims (at most 256 per tick, as for records) with `claim_expired`. Removing a member from a group releases its artifact claims with `member_removed`.
6. **Authority.** A new grant shape `claims:read|acquire`, checked under the live ceiling at every call. Repository kinds also need `repo:<alias>`. Force release needs the namespace supervisor, as `records.force_release` needs the collection's.
7. **Gate check: descriptor field `claims`.** An installed operation declares which of its arguments name claimable keys, as JSON pointers: `{"repository": "/repository", "branch": "/branch", "change": "/number", "paths": true}`.
   - Before dispatch, the kernel refuses the call if a declared branch or change is held by another principal (`artifact_claimed`).
   - With `paths: true`, the kernel puts the repository's live path claims into the operation context as `context.claims = {ours: [...], theirs: [...], required: bool}`, each entry `{key, holder, epoch, expires_at}`. The worker compares them with the paths it computes from the change.
   - The `vcs` package declares the field on `vcs.push_branch` (branch and paths), `vcs.open_change` (branch), `vcs.comment`, `vcs.review` and `vcs.merge` (change). `vcs.push_branch` refuses a change touching a `theirs` key, and with `required` a path outside every `ours` key.
8. **Events.** `cardea.artifact.claimed`, `cardea.artifact.released` and `cardea.artifact.claim_expired`, subject `<repository>/<kind>/<key>` (or `<namespace>/name/<key>`), with holder, epoch and reason.

## Integration

- **Authority.** No new path around the ceiling: every operation is a built-in checked per call; the gate check only adds refusals.
- **State ownership.** The kernel owns claims. The repository host knows nothing of them; its branch rules remain a second guard (ADR-037).
- **Compatibility.** Additive. Without claims, every gate behaves as before. `claims: required` is off unless a repository's registry entry sets it.
- **Team kit.** Members are told to claim the paths and named artifacts they will build before they start, to list claims before choosing work, and to release when their change merges. That is instruction text, not kernel behaviour.
- **Operational cost.** One table and one index; the gate check is one indexed query per call.

## Limits

- **Snapshot at dispatch.** A push is checked against the claims live when it was dispatched. A conflicting claim taken during the push is not seen; the window is the call's duration. The later holder's own push is then refused for touching a path the first change already merged into its branch only if that path is still claimed by the first holder.
- **Inside the workspace, a claim is advisory.** Nothing stops an agent from editing a path it does not hold; it cannot push it.
- **Exclusive only.** Shared (read) claims are not provided.
- **No merge-time path check.** `vcs.merge` checks the change claim, not paths. A change pushed under a claim can be merged after the claim ends.

## Implementation status

- **Selected:** this decision.
- **Implemented:** 2026-12-08, portable tests only (migration `m34_artifact_claims`). The table, the four built-in operations and the `claims:` grants, the descriptor field `claims` with the kernel's check before dispatch and `OperationContext.claims` (carried into confined workers), the push gate in `cardea-vcs-ops` with the paths read from the bundle, the gate on `vcs.close_change` and `vcs.hand_over` too, `claims: required` in the repository registry, upkeep (attempt renewal, the minute tick, member removal), the `cardea.artifact.*` journal events, and the team kit's grants and instructions for workspace roles. All nine acceptance tests have a portable test: 1 and 2 in `test_artifact_claims.py` (concurrency over threads) and `test_artifact_keys.py`; 3, 7, 8 and 9 in `test_artifact_claims.py`; 4, 5 and 6 in `test_artifact_claims_vcs.py` (in process) and `test_artifact_claims_confined.py` (the installed descriptors in their confined worker).
- **Verified on Debian:** nothing. No run under the real `vcs` profile, with the host's registry file or against a real repository host.

### Implementation notes (2026-12-08)

Choices the Decision leaves open, and where the code goes beyond or differs from it:

- **A third grant action.** `claims:read|acquire|force_release`, not two. With only `claims:acquire`, every member of a team would hold the right to force-release, because the supervisor of every member's task is the owner who holds `groups.manage`; the grant is what keeps force release the supervisor's act. "The namespace's supervisor" is a task whose supervisor holds `groups.manage` in the namespace, live, and `claims:force_release`; otherwise `namespace_supervisor`. The team kit grants it to no role.
- **Scope.** The Decision's one live row per `(repository, kind, key)` is host-wide for `path`, `branch` and `change`: repository aliases come from the host's one registry and are shared by every namespace, so a key is held once whichever namespace holds it, and its epoch continues across namespaces. A `name` belongs to its namespace (`(namespace, key)`). A row's `namespace` is its holder's. `claims.release` and `claims.force_release` find a claim only in the caller's namespace, so only the holder's namespace supervisor takes a claim back (`claim_not_found` from another). `claims.list` shows the live claims of a repository to anyone with `claims:read` and `repo:<alias>`, from every namespace, each with its `namespace`, holder and lease; names only in the caller's namespace. The kernel's check before dispatch and the gate's snapshot read every namespace's claims.
- **Own claims do not conflict.** A principal may hold overlapping claims (`apps/web/` and `apps/web/static/app.css`); only another holder's claim conflicts, and an equal key of its own is a renewal.
- **A file and its directory.** The subtree `apps/web/` includes the name `apps/web`, so a file claim `apps/web` and the subtree conflict: one repository cannot have both.
- **Names may hold `/`.** The namespace identifier rule has no `/`, but the example `api:/v1/tasks` needs one, so a name is the identifier rule with `/` added. A name never conflicts with another name unless they are equal.
- **Keys are refused, not corrected.** A path that is not NFC, or has an empty, `.` or `..` segment, a control character or a leading `/`, gets `claim_key_invalid`. Changed paths, on the other side, are NFC-folded before they are compared, so a decomposed spelling of a claimed path conflicts. Comparison is case-sensitive, as git's.
- **The holder's limit** is a constant of 16 live claims (`ArtifactClaims.max_per_holder`), not configuration.
- **Whole numbers.** `lease_seconds` and `limit` accept an integral float (`3600.0`, which JSON Schema calls an integer) as that integer; a change number must be an integer or a string of digits.
- **Renewal.** An attempt start extends the holder's live claims to the attempt's deadline plus 120 s with no condition. The record claims' extra rule (no extension after a failed attempt, `attempt_renewal`) is not carried over, as the table has no column for it. A holder that stops running keeps its claims until its lease ends.
- **Two columns beyond the Decision's list:** `receipt_id` and `release_receipt_id` record which call took and which gave back a claim, so a crash between the commit and the receipt reconciles from the store. A renewal changes no row's marker and is reported as not applied; calling it again is harmless.
- **The gate.**
  - A declared branch or change held by another principal refuses the call before it is admitted, as a missing `repo:<alias>` grant does: the agent gets `artifact_claimed`, and no receipt exists. A claim on a change therefore also refuses the reviewers' `vcs.comment`, `vcs.review` and `vcs.merge` of it. Claim paths and names to build without that effect.
  - The paths of a push are the union of two readings of the bundle, both made with git in the worker. The first is every commit the host does not have (`git log --root --cc --no-renames --name-only`): a rename lists both paths, a path a later commit reverted still counts. A merge commit lists only what differs from every parent, so that alone let a merge that takes a claimed file from an older parent, deletes it, or keeps its own side of a conflict list nothing (review finding). The second is the net change against the repository's default branch, as the host names it: the diff from the merge base of the head and that branch to the head (a head with no merge base changes its whole tree). It is what the branch changes on the default branch, so it neither lists what the default branch gained after the branch forked, nor what a merge of the default branch brought in. Reading the default branch costs the push one request to the host (`GET` of the repository) before it can refuse; an empty repository has no default branch yet and only the first reading. Git runs without the system configuration (`GIT_CONFIG_NOSYSTEM`) and with `--root`, so `log.showRoot` cannot hide an orphan root's files. A path that is not valid UTF-8 refuses the change (`change_invalid`).
  - A `vcs.push_branch` whose context carries no claims, as one dispatched from a descriptor installed before the field existed, is refused (`claims_unavailable`), never allowed to skip the check.
  - `claims: required` is a field of the repository registry (`CARDEA_REPOSITORIES`), which the kernel reads when it dispatches the push, as it does for `env.try`. The deprecated package files cannot set it. More than 2048 live path claims in a repository fail the call (`claims_too_many`) instead of truncating the gate's view.
  - `vcs.close_change` and `vcs.hand_over` declare the change claim as `vcs.comment`, `vcs.review` and `vcs.merge` do, so the team lead's closing or handing over of a pull request another principal holds is refused too.
  - The descriptors' `version` is not changed: the field only adds refusals, and their digest changes.
- **Reading.** `claims.list` needs `claims:read`; a repository's claims need `repo:<alias>` as well, so an unfiltered list shows the caller's namespace's names and the repositories the caller may use, with every namespace's claims there.
- **Journal.** Event triggers may match `cardea.artifact.*` (the journal adapter exposes them like `cardea.record.*`). Renewing writes no event; a claim lapsed and swept inside `claims.acquire` is a `claim_expired` event whose actor is the acquirer.

These notes also amend [ADR-037](037-coding-and-vcs-operations.md) for the vcs operations: among the rules checked before any network call (its slices 4 and 5), a branch, a pull request or a path another principal holds is now refused, and the refusal is a definite failure that sends nothing.

## Revisit

- If claims must span hosts (one repository worked by teams on different kernels), a shared lease service such as etcd becomes necessary.
- If agents need to read-lock (for example, a frozen API while others build against it), add shared claims with the RFC 4918 compatibility rules.
- If the repository host adds atomic, leased, subtree locks, mirror claims to it as a second guard.
