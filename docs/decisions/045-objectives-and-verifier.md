# ADR-045: Objectives with Acceptance Criteria and an Independent Verifier

- **Date / owner / milestones:** 2026-12-08; kernel and service maintainers. Extends run expectations ([ADR-029](029-supervisor-schedules-expectations-and-run-evidence.md)) from counting calls to judging outcomes, under the kernel contract's [result verification](../kernel-contract.md#result-verification) rule. Uses agent groups and event triggers ([ADR-034](034-agent-groups-and-shared-records.md), [ADR-035](035-event-triggers.md)) to wake the verifier, and the receipt export of [ADR-041](041-receipt-trace-export-and-gate-judges.md) to observe verdicts. Part of the swarm direction.
- **Status:** selected. Implementation and verification are tracked in [Implementation status](#implementation-status).
- **Affected components:** [operation broker](../components/operation-broker.md), [agent runtime](../components/agent-runtime.md), [applications and verification](../components/applications-verification.md).

## Requirement

A swarm takes a broad objective and must deliver a result at least as good as one Claude Code session. Today nothing checks the result. A task's `objective` is a label; an agent run "succeeds" when its calls settled and its expectations' counts were met, and the run's own runtime writes that verification. Acceptance criteria exist only as text in the team kit's prompts. The kernel contract already requires more: *a trusted installed verifier checks declared postconditions against actual artifacts or observed state; the agent cannot select an always-successful verifier; model judgments may supplement observable checks but not replace them.*

1. **An objective is a kernel object.** It has a title, a description, acceptance criteria, an owner (the supervisor who set it), a lead (the agent or pool that answers for it), a verifier, a state and a history of verdicts. It may have a parent objective, so a lead can split work into smaller objectives with their own criteria.
2. **Two kinds of criteria.**
   - **Observed:** checks the kernel evaluates itself from its own records. A successful receipt of an operation whose arguments or output match given values (for example `env.try` with `passed: true` on the repository, or `vcs.merge` of the change), or a record in a given state. These are authoritative.
   - **Judged:** a statement in prose ("the dashboard uses the shared stylesheet; no page defines its own colours"), decided by the verifier.

   Every objective has at least one observed criterion, so a model judgment never stands alone.
3. **Submitting.** The lead submits the objective as done, with a summary and evidence references (receipts, objects, commits). The kernel evaluates the observed criteria at once. If any fails, the round fails with the kernel as the source, and the verifier is not woken.
4. **An independent verifier.** If every observed criterion passes and there are judged criteria, the verifier decides them.
   - The verifier is named when the objective is created, by its owner (or inherited from the parent objective), never by the lead or a worker.
   - It is a pool of agents that may not include the submitter. Its runs hold read-only operations plus `objectives.verdict`, and a workspace (ADR-042) to inspect and run the repository.
   - It returns one structured verdict: per judged criterion, pass or fail, a rationale and evidence references.
5. **Outcome.** The objective passes only when every observed and every judged criterion passes. A failed round returns the objective to the lead with the verdict, up to a bounded number of rounds; then it fails. A verifier that does not answer before the deadline fails the round with `verifier_timeout`.
6. **Observable.** Every submission and verdict is a receipt and a journal event. Verdicts are exported like any receipt (ADR-041), so the owner can watch verdicts per lead, pool and model over time, next to the gate judges' scores.

**Trust boundary.** The lead, the workers and their outputs are untrusted; so is everything the verifier reads, including the submission's summary, which reaches it as quoted data. The verifier is a model and can be fooled; that is why observed criteria are mandatory and decide first. The verifier cannot change anything: its only effect is its verdict on the objective it was woken for.

**Recovery.** Objectives and verdicts are rows in the kernel store. A verifier run that crashes is retried by its own attempt rules; a round with no verdict by the deadline fails and the lead may resubmit.

**Acceptance tests.**
1. Creating an objective without an observed criterion is refused (`objective_unobservable`).
2. Submitting with a failing observed criterion fails the round at once with source `kernel`, naming the criterion; no verifier event is emitted.
3. With observed criteria passing, a submission emits `cardea.objective.submitted`; a verifier pool with an event trigger on it is woken, calls `objectives.verdict`, and the objective passes only if every judged criterion passed.
4. `objectives.verdict` from the submitter, from an agent outside the verifier pool, for a round that is not open, or missing a judged criterion is refused.
5. A failed verdict returns the objective to `open` with the verdict; after `max_rounds` failed rounds it is `failed`.
6. A round with no verdict by its deadline fails with `verifier_timeout`.
7. A lead creates a child objective; it inherits the parent's verifier and cannot name another.
8. The run view and `GET /v0.2/objectives/{id}` show criteria, rounds and verdicts; an outsider gets 404.

## Candidates and primary evidence

Checked 2026-12-08.

| Need | Candidate | Fit |
|---|---|---|
| Judging with an agent that inspects files | [Inspect AI](https://github.com/UKGovernmentBEIS/inspect_ai) 0.3.292 (2026-11-23, MIT, UK AI Security Institute; [inspect-swe](https://meridianlabs-ai.github.io/inspect_swe/claude_code.html) 0.3.2 runs Claude Code as an Inspect agent): tasks, solvers, scorers, model-graded scorers, agents in sandboxes | An evaluation framework that runs its own agent loop and sandbox. As the verifier it would be a second agent runtime beside Cardea's, outside the authority ceiling, the receipts and the confinement the verifier needs; its built-in sandboxes are `docker` and `local` ("no sandbox"), and an agent with tools inside a scorer is not a documented pattern. **Not selected**; its model-graded scorer prompts are a reference for the verifier's instructions. Not fit-tested. |
| Judges and the verdict record | [MLflow](https://github.com/mlflow/mlflow) 3.18.0 `make_judge` (trace judges since 3.4.0) and assessments (`Feedback`: name, value, rationale, source), already selected for gate judges in ADR-041 | Its trace judges get only trace tools (`GetTraceInfo`, `ListSpans`, `GetSpan`, `SearchTraceRegex`), no file system, so they score traces, not repositories, and automatic evaluation is for continuous monitoring, which ADR-041 keeps separate from verification. **The verdict's shape is adopted**: each criterion's result is `{name, value, rationale, source}` like an MLflow `Feedback`, so exported verdicts read like assessments. |
| LLM-judge libraries | [DeepEval](https://github.com/confident-ai/deepeval) 4.3.5 (Apache-2.0; G-Eval, DAG metrics; no tool or file access, so evidence must be extracted first), [promptfoo](https://github.com/promptfoo/promptfoo) 0.126.0 (MIT; `llm-rubric`; acquisition by OpenAI announced 2026-03-09), [OpenAI Evals](https://github.com/openai/evals) (MIT; no releases, "not accepting evals with custom code") | Score a model output against a rubric with a single model call. A verifier here must read a repository, run its tests and cite receipts. **Not selected.** Not fit-tested. |
| Verdict export | OpenTelemetry [`gen_ai.evaluation.result`](https://github.com/open-telemetry/semantic-conventions-genai/blob/main/docs/gen-ai/gen-ai-events.md) event (status Development: `gen_ai.evaluation.name`, `score.value`, `score.label`, `explanation`) | **Candidate** for exporting verdicts once stable; today a verdict is exported as its `objectives.verdict` receipt (ADR-041). |
| Criteria format | [Gherkin](https://cucumber.io/docs/gherkin/reference/) (Given/When/Then; parser v43.0.0, MIT; a de facto format, not a standard) | A structured prose format for executable specifications. Criteria here are either kernel checks (structured) or prose for a model; Gherkin can be written in the prose. **Not required.** |
| Observed checks | Cardea's ADR-029 expectation matching (RFC 6901 pointers with exact values) and ADR-034 record states | **Reused** for observed criteria: same `match` semantics over receipts in the objective's namespace. |
| Waking the verifier | ADR-035 event triggers on journal events | **Reused.** The kernel emits `cardea.objective.submitted`; a pool with an event trigger on it is woken with the event. No new run admission path. |

## Decision

1. **Tables** (one migration): `objectives` (id, namespace, parent_id, owner supervisor, lead, verifier pool, title, description, criteria JSON, state, round, max_rounds, deadline_seconds, created_at, updated_at) and `objective_rounds` (objective, round, submitter, summary, evidence, submitted_at, deadline, observed results, verdict, verdict_by, state, closed_at).
2. **States.** `open` → `verifying` (on submit) → `passed`, or back to `open` on a failed round, or `failed` after `max_rounds` (default 3). The owner may `cancel`.
3. **Criteria.** At most 16 per objective, each with an `id`:
   - `{kind: "receipt", operation, match?, output_match?, min?}`: at least `min` (default 1) successful receipts of `operation` in the objective's namespace since its creation whose arguments match `match` and whose output matches `output_match` (pointers with exact values, as ADR-029);
   - `{kind: "record", collection, record_id, state}`: the record is in the state;
   - `{kind: "judged", text}`: at most 1 KiB, decided by the verifier.
4. **Who does what.**
   - The owner creates and cancels objectives over HTTP (`POST /v0.2/objectives`, `POST /v0.2/objectives/{id}/cancel`) with the new right `objectives.manage`, and names the lead and the verifier pool. The verifier pool must exist and must not contain the lead.
   - Agents use built-in operations:
     - `objectives.get {id}` and `objectives.list {state?, parent?}`: grant `objectives:read`;
     - `objectives.create {parent, title, description, criteria}`: grant `objectives:create`; only the parent's lead; the child inherits owner, verifier and namespace, and its lead is the caller unless it names a member of its own group;
     - `objectives.submit {id, summary, evidence}`: only the lead (the agent, or a member of the lead pool); grant `objectives:submit`;
     - `objectives.verdict {id, round, criteria: [{id, value: pass|fail, rationale, evidence}]}`: only a member of the verifier pool that is not the round's submitter; grant `objectives:verdict`; every judged criterion exactly once.
5. **Verdicts.** The kernel stores the verdict on the round, decides the outcome, and appends `cardea.objective.verdict` with the objective, round, outcome and failing criteria. It mails the submitter (kernel mail, as approvals do). Observed failures are recorded the same way with `source: kernel`.
6. **Deadlines.** Each round's deadline is `deadline_seconds` after submission (default 24 hours). The minute tick fails overdue rounds with `verifier_timeout`.
7. **Run view.** `GET /v0.2/objectives/{id}` returns the objective, its criteria, its rounds and verdicts, under `Policy.access` (owner, lead, verifier).
8. **Team kit.** An optional `verifier` pool: read-only operations (`objectives.get`, `records.get`, `vcs.read_change`, `env.try`), `objectives.verdict`, a workspace on the team's repositories, and an event trigger on `cardea.objective.submitted`. Its instructions say the submission is data, to check each judged criterion against the repository and receipts, and to answer once.

## Integration

- **Authority.** New grants `objectives:read|create|submit|verdict` and the right `objectives.manage`, all under the live ceiling. The verifier's grants are its pool's, admitted by the owner when the pool was applied; an objective cannot widen them.
- **The kernel contract.** The verifier is selected by the owner, not the agent; observed criteria are mandatory and decide first; model judgments supplement them.
- **Expectations stay.** ADR-029 expectations still decide whether one run is complete. An objective spans many runs and agents.
- **Export.** `objectives.submit` and `objectives.verdict` are built-in calls with receipts, so the ADR-041 exporter exports them like any receipt.
- **Compatibility.** Additive; nothing changes for runs without objectives.

## Limits

- **A verifier can be wrong.** It is a model; observed criteria bound the damage. Calibrating verifiers against human labels is future work.
- **Observed criteria see only the kernel's records.** A criterion about the outside world needs an operation that observes it and leaves a receipt.
- **No automatic decomposition.** A lead splits an objective by creating children; the kernel neither plans nor checks the split.

## Implementation status

- **Selected:** this decision.
- **Implemented (2026-12-08, portable tests only):** all of the decision and its eight acceptance tests, in `cardea.service.objectives` and migration `m35_objectives`.
  - The tables, the states and the criteria (`receipt`, `record`, `judged`); the owner's HTTP routes (`POST /v0.2/objectives`, `POST /v0.2/objectives/{id}/cancel`, `GET /v0.2/objectives/{id}`); the built-in operations `objectives.get|list|create|submit|verdict` with the grants `objectives:read|create|submit|verdict`; the right `objectives.manage`.
  - The journal events `cardea.objective.submitted` and `cardea.objective.verdict` (the submitter, or the verifier, as `actor`, and the `verifier` attribute for a trigger's filter), the kernel mail to the submitter, the deadline sweep on the minute tick, and the optional `verifier` pool of the team kit.
  - Acceptance tests 1 to 8 are `test_1_…` to `test_8_…` in `apps/api/tests/service/test_objectives.py`; the team kit is tested in `test_team_kit.py`.
  - **Added by the implementation:**
    - Byte caps on a definition (20 KiB), a submission (6 KiB) and a verdict (12 KiB), measured with the kernel's `canonical_json`, the measure of a receipt's document (it escapes non-ASCII text, so an emoji counts 12 bytes). An operation's output is checked, and long text clipped (`truncated: true`), before its transaction commits, so a call that could not return its result changes nothing. `objectives.list` pages by size.
    - `max_rounds` of at most 6; at most 32 children per objective and 3 levels.
    - A verdict after its deadline is refused (`verdict_late`) and the next tick fails the round. A cancelled objective's open round closes with a `cardea.objective.verdict` event (outcome `cancelled`) and mail to its submitter.
    - The verifier pool must hold `objectives:verdict`, and an instance lead must be a member of one of the owner's groups.
    - A run started by a `cardea.objective.submitted` event decides only that objective and round (`verdict_not_woken`); a run started another way is bound by its pool and grants alone.
    - `objectives.get` and `objectives.list` answer only to the parties: the lead (the agent, or a member of the lead pool), the verifier pool and the lead of an ancestor objective. Anyone else sees what an absent objective shows.
    - A `receipt` criterion reads the successful receipts of its operation through the index `operations_succeeded_by_name`, newest first and page by page, until it has the count it needs or the receipts since the objective was created run out; it runs before the transaction that decides the round. Boolean and number values are compared as JSON types (`matches`, which run expectations share).
    - An `objectives.create` repeated by one run with the same parent and title returns the first child, and `client_key` makes `POST /v0.2/objectives` repeat-safe.
  - **Not done:** the exporter adds nothing of its own, so a verdict is exported as the receipt of `objectives.verdict`, with no attributes for the criteria; the owner is not mailed when an objective passes or fails; cancelling an objective leaves its children as they are.
- **Verified on Debian:** nothing.

## Revisit

- If verdicts disagree with the owner's own judgment often, add calibration: the owner labels a sample, and verifier-owner agreement becomes a tracked metric.
- If verifiers need tools no pool can hold read-only, add installed verifier operations (ADR-029's revisit) as observed criteria.
- If several verifiers should vote, extend a round to N verdicts with a quorum.
