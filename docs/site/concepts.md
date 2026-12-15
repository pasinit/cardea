# Concepts

Cardea is an execution kernel for teams of agents. A **team** is a group of members (a team lead, developers, reviewers) that share a list of work items. Every action a member takes is a call the kernel checks against that member's grants and records as a receipt.

- **Work items** move along a fixed state machine (open, ready, in progress, in review, approved, done). Only named transitions move them.
- **Claims** stop two members building the same thing; a claim lapses unless the holder keeps working.
- **Runs** are the units of agent work. A run has a time limit and a budget; a failed run is retried or woken by the supervisor.
- **The supervisor** is the owner's own principal. It pauses and resumes a team and answers what needs the owner.
- **The dashboard** shows each team as running, stalled, blocked or paused, and what needs you.

See the [kernel contract](../kernel-contract.md) for the exact semantics and [getting started](../getting-started.md) for a first run.
