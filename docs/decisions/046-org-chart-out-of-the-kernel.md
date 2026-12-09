# ADR-046: The Org Chart Moves Out of the Kernel

- **Date / owner / milestones:** 2026-12-08; kernel and service maintainers. Amends the shared records and state machines of [ADR-034](034-agent-groups-and-shared-records.md) (decisions 2 and 3, and the turn, reminder and owner amendments of 2026-12-05 and 2026-12-06). Part of the swarm direction: the kernel offers primitives (objectives, claims, records, mail, receipts, budgets), and a lead agent, or a team kit, decides how work is organised.
- **Status:** selected. Implementation and verification are tracked in [Implementation status](#implementation-status).
- **Affected components:** [operation broker](../components/operation-broker.md), the team kit (`deploy/team-kit`).

## Requirement

ADR-034 says the kernel "contains no workflow vocabulary. It has no roles, reviews, assignments, orders or states of its own". Since then, several amendments put one team's process into kernel code:

| Kernel code | Team process it hardcodes |
|---|---|
| `waiting.py` | The roles `dev`, `ux`, `pe`, `tl`, `owner` and `merger`. The collection `work` and its states. Review order: the item's `required_reviewers`, defaulting to `tl`. `REQUEST_CHANGES` goes to `dev`; the last approval goes to `merger`. A role is read from a pool's name suffix. |
| `operation_runtime.py` | `vcs.open_change`, `vcs.push_branch` and `vcs.review` move the turn. |
| `records.py` | A transition citing `vcs.hand_over` into `in_review` restarts review. |
| `turns.py` | Hourly reminders, at most six, for `work` items waiting on `tl`, `pe` or `ux`. They wake the pool named like the role. |
| `needs_owner.py` | The owner's queue is `work` items waiting on `owner`. Mock detection (`mock v<N>` in the title, `mock_version`, `mock_url`). Decisions are written to the `decisions` collection titled `Mock approved: <record_id> v<N>`. Afterwards the turn passes to `tl`. |
| `owner_notice.py` | Emails the owner about `work` items waiting on `owner`. |
| `responses.py` | `waiting_on` is a closed enum of those six roles. |

A team organised differently cannot use any of this, and a lead agent that splits an objective its own way gets none of it. A swarm must be able to choose its own organisation.

1. **No workflow vocabulary in kernel code.** No role names, no collection names, no operation names of an operations package, no title patterns. The kernel keeps the mechanisms, and a collection's configuration names everything.
2. **The same behaviour for today's teams.** A team kit configuration reproduces exactly what the deployed teams have today:
   - the turn moves on the same events;
   - the same reminders fire;
   - the owner's queue, decision titles and notices are unchanged.

   An existing store keeps working across the upgrade without a re-apply.
3. **Configuration is checked when applied.** A turn configuration that names unknown states, values or fields is refused at apply, like the rest of a collection.

**Trust boundary.** Unchanged. Turn configuration is supervisor-applied collection configuration (ADR-034). Nothing in it grants authority: it only says which data fields the kernel writes when events it already records happen.

**Acceptance tests.**
1. With the team kit's configuration, every existing test of turns, reminders, the owner's queue, owner decisions and owner notices passes unchanged.
2. A collection with a different turn configuration (other values, other operations, other pools, no owner) behaves per its configuration; nothing refers to `work`, `tl` or `vcs.*`.
3. A collection without a turn configuration gets no turn fields, reminders or owner queue.
4. Apply refuses a turn configuration that names an unknown state, a value outside `values`, a field outside the collection's schema or a pool name that is not an identifier.
5. An upgraded store whose `work` collection predates this change keeps its turn behaviour (migration).
6. No kernel module outside the migration names `work`, `decisions`, `tl`, `pe`, `ux`, `dev`, `owner`, `merger`, `mock` or a `vcs.*` operation in turn, reminder or owner code. A test greps for them.

## Candidates and primary evidence

Checked 2026-12-08. The question is whether a standard or an engine should carry the configurable part, or whether ADR-034's configured state machines should be extended.

| Candidate | What it offers | Fit |
|---|---|---|
| [SCXML](https://www.w3.org/TR/scxml/) (W3C Recommendation, 2015) | Statecharts with events, guarded transitions and `<assign>` to a data model. | **Semantics borrowed.** A turn rule is an event-triggered assignment to the record's data, as SCXML's `<transition event>` with `<assign>`. The collection's state machine is already flat and configured (ADR-034 decision 3); a statechart interpreter would replace it, not extend it. |
| [BPMN 2.0](https://www.omg.org/spec/BPMN/2.0.2/) engines: [SpiffWorkflow](https://github.com/sartography/SpiffWorkflow) (Python, LGPL-3.0), [Camunda](https://camunda.com/) and [Flowable](https://www.flowable.com/) (JVM) | Full process engines: user tasks, lanes (roles), timers and their own persistence. | **Rejected for this change.** Adopting one moves state ownership out of the kernel store and transactions. ADR-021's process-engine question stays open for company processes. Turns here are a few fields on records the kernel already owns. |
| [Serverless Workflow](https://serverlessworkflow.io/) (CNCF) | A DSL for orchestrating functions and events. | **Rejected.** It orchestrates calls, and the kernel's calls are already receipted operations; it has no notion of a record's turn. |
| GitHub [required reviews](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-protected-branches/about-protected-branches#require-pull-request-reviews-before-merging) and [CODEOWNERS](https://docs.github.com/en/repositories/managing-your-repositorys-settings-and-features/customizing-your-repository/about-code-owners) | An approval chain: required approvers, approvals recorded, a change request dismissing an approval. | **Semantics adopted** for the approval chain: approvals collect per approver, a change request removes the requester's approval and returns the turn, completion passes the turn on. |
| [CEL](https://github.com/google/cel-spec) (already used for guards, ADR-034 and ADR-036) | Expressions over records and arguments. | **Reused** for event matching (`match` with exact values, as ADR-029). No new expression language. |

## Decision

1. **A `turn` block on a collection** (`CollectionSpec.turn`, the model in `apps/api/src/cardea/service/turn_spec.py`), absent by default:
   - **`values`**: the allowed turn values, identifiers, at most 16.
   - **`live_states`**: states in which events move the turn. **`board_states`**: states in which boards show it. Both are subsets of the collection's states. A terminal state clears the turn, as today.
   - **`hold_argument`** (default `waiting_on`): the transition argument that sets the turn directly (a hold or a question). It is validated against `values`.
   - **`chain`**: an ordered approval chain.
     - `required_field` (a list field in the item's data) and `default_required`: the approvers needed. The item says who is needed, the block says in which order they are asked: the order of `values`.
     - `approvers` (optional, default `values`): the values that may approve or be required. `required_field` is filtered to them, a caller is an approver only if its pool suffix is among them, and `default_required` must be within them.
     - `approved_field`: where approvals collect.
     - `approver`: how the caller is named. `pool_suffix` is the last segment of its pool; it must be one of `approvers`.
     - `start`: operations that restart the chain at the first required approver.
     - `approve` and `request_changes`: an operation, plus exact `match` values on its arguments.
     - `on_changes`: the value after a change request.
     - `on_complete`: the value after the last approval.
     - `restart`: a transition into a state that cites one of the given operations restarts the chain.

     Semantics follow GitHub's required reviews.
   - **`reminders`**:
     - `pools` maps a turn value to a pool name;
     - `every_seconds` and `max` set the cadence.

     Each due interval wakes the first active member of that pool in the holder's group, as `turns.py` does today.
   - **`owner`**:
     - `value`: the turn value that means "the group's supervisor";
     - `hand_to`: the value after an owner decision;
     - `decisions_collection`: where decisions are written;
     - `approval`: a `label`, `version_field`, `url_field` and `title_pattern`, for items that ask the owner to approve a versioned artifact.

     Decision titles are `"<Label> approved: <record_id> v<N>"`, `"<Label> changes requested: <record_id> v<N>"` and `"Owner answer: <record_id>"`. With label `mock` they are exactly today's titles. Owner notices use `value` and `live_states`.
2. **Kernel code reads the block.**
   - `waiting`, `turns`, `needs_owner`, `owner_notice`, `operation_runtime`, `records`, `group_overview` and `team_status` take every name from the collection's `turn` block, never from constants.
   - A settled operation that names a `record_id` moves that record's turn if its collection's chain lists the operation. Record IDs are unique across collections.
   - `waiting_on` in responses is a string.
3. **The team kit renders today's process** as the `work` collection's `turn` block:
   - values `dev`, `ux`, `pe`, `tl`, `owner`, `merger`;
   - the `vcs.*` chain;
   - reminders for `tl`, `pe` and `ux`;
   - owner `owner` with `hand_to: tl`, `decisions`, label `mock`.
4. **Migration** (one revision): a stored collection named `work` whose states include `in_progress` and `in_review`, and which has no `turn` block, gets exactly that block. The migration is data; it is the only place the old names remain.

## Integration

- **Authority.** Unchanged; nothing in a turn block authorises anything.
- **Compatibility.**
  - The migration gives existing stores their behaviour.
  - A collection spec without `turn` keeps its digest (the field is left out when absent).
  - `waiting_on` widens from an enum to a string in responses, so clients that matched the enum still see the same values.
- **Team kit.** Its instructions and CEL guards still name `tl`, `owner` and the rest. That is the team kit's own vocabulary, where it belongs.
- **Not in this change.**
  - The team kit's move to a lead plus workers working from objectives (ADR-045) is team-kit work, not kernel work.
  - `team_status` still builds its "changes" section from `vcs.*` receipts. That is an operations package's vocabulary, not the org chart, and is left for a separate change.

## Implementation status

- **Selected:** this decision.
- **Implemented (2026-12-08, portable tests only), the turn core:**
  - `CollectionSpec.turn` is validated at apply (`TurnSpec.check`) and left out of the stored spec and its digest when absent.
  - `waiting.py`, `turns.py` (reminders), the settled-operation hook (`records.move_turn`, called by `operation_runtime.py`), the transition hooks in `records.py` and the readers in `group_overview.py`, `team_status.py` and `responses.py` (`waiting_on` is a string) take every name from the collection's block.
  - `records.turn_of` and `records.turns_of` load it.
  - Migration `m36_turn_spec` gives a stored `work` collection the team's block and recomputes its digest, so a re-apply of the team kit is unchanged.
  - The team kit renders the block (`work_turn`).
  - Acceptance tests 1 (turns and reminders), 2, 3, 4 and 5 and the grep of test 6 for `waiting.py`, `turns.py`, `operation_runtime.py`, `group_overview.py` and `turn_spec.py` are in `test_turn_core.py`, `test_waiting.py` and `test_team_kit.py`.
- **Differences from the code it replaces** (deliberate):
  - An invalid `args.waiting_on` (a value outside `turn.values`) is a clean `OperationRejected("waiting_on_invalid")`; before, it escaped as a fault and left an uncertain outcome (the team kit's CEL guard kept it from happening).
  - The reminder tick reads at most 64 records per collection with reminders, ordered by arrival, where it read 64 for all of `work`.
  - Only `chain.approvers` may approve or be required; the kit sets `ux`, `pe`, `tl`, as the old constants did.
  - The migration fits the block to the collection (`live_states` and `board_states` keep only states the collection has and does not finish in) and leaves a collection that cannot hold it (a board state missing or terminal, a closed schema without the fields) unchanged.
  - A stored `turn` block that does not fit its collection (it cannot be applied, but an edited store or a later schema change could produce one) is ignored on load, with one warning per process, so one collection cannot stop the claim sweeps of every namespace; apply still refuses it.
- **Implemented (2026-12-08, portable tests only), the owner's queue and notices:**
  - The owner's queue and notices (`needs_owner.py`, `owner_notice.py`) read the collection's `turn.owner` block: the owner's value, the live states, the approval's label, version and link, the decisions collection and the hand-off. They name no collection, role or title; a test scans both modules for those names (acceptance 6, for these modules).
  - `NeedsOwnerItem.kind` is a string: `question` or the approval's label (`mock` for the team kit). `mock_version` and `mock_url` keep their names.
  - They load collection specs through `records.load_spec` and `records.turn_of`, and write the hand-off with `waiting.apply`.
- **Verified on Debian:** nothing.

## Revisit

- If a team needs turns on more than one field, or approval chains with quorums, extend `chain` rather than adding code paths.
- If company processes need timers, lanes and human tasks across systems, revisit a BPMN engine under ADR-021.
