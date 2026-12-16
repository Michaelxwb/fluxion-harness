---
name: cf-task-align
description: Produce frontend/backend design and manual acceptance scenarios.
---
<!-- code-flow:v1 -->
Read the requirement PRD or user brief. Work in this order:

1. Input investigation (before writing any design)
   - Read the applicable Spec rules: run `code-flow spec list --json`, then read the relevant `.code-flow/specs/<path>.md` files or run `code-flow spec inject --path <file> --full` for the paths you expect to touch. Do not assume Task `Spec-Refs` exist yet.
   - Read the relevant existing code from entry points to side effects: entry/function, callers, external contracts, data model, existing tests and fixtures, reusable helpers and project conventions.
   - Record evidence as file paths, functions or Spec rule IDs. Anything without evidence is "unknown" with how to confirm it; never present a guess as fact.
   - List current behavior, affected callers/tests, reusable mechanisms, constraints, what must not change, and unknowns.

2. Choose the design template
   - Read `.code-flow/templates/design-lite.md`, `design-full.md`, or `design-frontend.md` as appropriate; full-stack requirements keep frontend and backend design separate.
   - If an older project template lacks a section required below, put the content under the closest existing section or tell the user to run `code-flow init`; do not abort.

3. Write the design reasoning before filling the template
   - Current state and boundaries: evidence-backed; affected entry points, callers/contracts/tests, reusable mechanisms, out-of-change scope, unknowns.
   - Model and invariants: core objects, single source of truth, ownership, state transitions, invariants with behavior on violation (when state, data or flow is involved).
   - Failure and side-effect matrix: one row per side-effecting step; what already happened on failure or interruption between steps, observable result, retry/idempotency, evidence retention, compensation, resource cleanup (when external calls, async, retries or writes are involved).
   - Concurrency and consistency: shared mutable state or multiple writers; what can change across await/lock/transaction boundaries; how to prevent duplicates, stale owners or lost updates. Otherwise write one line N/A with reason.
   - Contract and data evolution: interface contract changes and old-caller compatibility; data migration/backfill/rollback when persistence format changes.
   - Performance and resources: only when hot path, frequency or data size matters; give order-of-magnitude, complexity/IO basis and measurement method; no unsupported numbers.
   - Decisions and trade-offs: rejected alternatives, reason, reversibility for non-trivial choices.
   - Non-goals, assumptions, and open questions with blocking flag and owner.
   - Every `[按需]` section follows its trigger: hit -> expand; miss -> write one line N/A with reason. Writing N/A for a hit trigger is incomplete.

4. Derive scenarios from the failure matrix
   - Scenarios are not only the happy path: failure, boundary, unknown, partial success and re-entry/replay map to S-/E-/B- IDs or state that only automated tests cover.
   - Keep scenarios bidirectional with the design, but keep them a manual test reference: goal, preconditions, numbered user steps, observable expected result and owner.
   - Do not write E2E code, selectors, internal API codes or implementation details unless the user can observe them.

5. Design self-check (fix and repeat before stopping)
   - Every requirement/acceptance condition has a design landing point and verification.
   - Every invariant has the behavior on violation and a test or scenario.
   - Every side-effecting step answers: retryable? evidence retained? resources cleaned?
   - Every async/concurrency boundary states ownership and version/duplicate checks.
   - Every migration/backfill is idempotent, pre-checkable and rollback-able.
   - Every performance claim has complexity/batch/measurement basis.
   - Every open question has an owner and states whether it blocks implementation.
   - Name the top 3 assumptions/risks most worth challenging in review.
   - Every applicable Spec Rule has a row in the Spec Compliance Matrix.

6. Output for review
   - Write:
     - `.code-flow/tasks/<date>/<requirement>/<requirement>.frontend.design.md`
     - `.code-flow/tasks/<date>/<requirement>/<requirement>.backend.design.md`
     - or one `<requirement>.design.md` for a single domain
     - `.code-flow/tasks/<date>/<requirement>/<requirement>.scenarios.md`
   - Do not only say "please review": ask the user to confirm invariants, failure matrix, trade-offs, data/migration plan and non-goals.
   - Config, Specs and templates must be read as they are; never run or copy old manifest, design-lint, stage-gate or E2E commands.

Design rules:
- full-stack requirements keep frontend and backend design separate;
- scenarios use S-/E-/B- IDs for traceability, but are written for a human tester: goal, preconditions, numbered user steps, observable expected result and owner;
- scenarios are manual acceptance assets, not a manifest or blocking gate.

Stop after writing design and scenarios. Do not start planning or code until the user explicitly confirms. When confirmed, continue with `cf-task:plan`.
