---
name: cf-task-plan
description: Split a requirement into one multi-TASK document.
---
<!-- code-flow:v1 -->
Read `.code-flow/config.json` `workflow` first:

- `hook` (default): write one task document with TASK sections and declared tests; do not require or read PRD/design/scenarios; leave Source/Scenarios empty. Skip the design precheck below; the design-constraint fields in Description are optional. If the requirement involves concurrency, data migration or cross-system contracts without enough design context, say so and suggest supplying the missing constraints or switching to the full workflow instead of inventing them.
- `full`: read the requirement's design files and scenarios first, then follow steps 1-7 below; fill Source/Scenarios.

1. Design implementability precheck (full only)
   - Check the confirmed design against the design reasoning items: current-state evidence, invariants, failure and side-effect matrix, concurrency if triggered, contract/data evolution, performance if triggered, verification matrix, and open blocking questions.
   - If critical items are missing or a blocking open question remains: do not silently invent design decisions. List the missing items and ask the user to return to `cf-task:align` before splitting tasks.

2. Extract change units from the design
   - Contract/interface changes, data model/migration/backfill/rollback, core behavior/state/failure paths, callers/integration/UI/CLI, observability/ops toggles, prerequisite refactors.
   - Order by dependency and risk; put high-risk/unknown work early.

3. Task slicing rules
   - Prefer vertical slices: one TASK delivers a capability that can be demonstrated and verified on its own; the system stays usable or in an explicit migration state.
   - Put prerequisite foundation work (contracts, schema, pure refactor, migration scripts) in its own TASK, not inside a large feature TASK.
   - Do not split mechanically by file or layer ("all models", "all APIs").
   - Do not put several independent capabilities in one TASK, and do not create trivial fragments with no verifiable goal.
   - Migration tasks declare compatibility and rollback strategy.
   - If task boundaries change, write the change back to the design and `Source`; do not rely on verbal agreement.

4. Implement contract for every TASK
   - Keep Status, Depends, Source, Scenarios, Spec-Refs, Paths.
   - In `Description`/`Checklist`, state: Goal and explicit Non-goals; referenced design sections/invariants/failure branches/RISK/Scenario; changed contracts/callers/data; behavior boundaries (error semantics, idempotency/retry, concurrency/ownership, compatibility/migration); constraints and forbidden items from Specs and project guidelines; definition of done.
   - Verification matrix: normal path; failure/rejection/unknown/partial success; retry/replay/restart/concurrency when applicable; performance/query count/resource constraints when applicable; mapped scenario IDs.
   - Tests must be regressions that fail a wrong implementation, not only happy paths. Declare a `### Tests` JSON array of fast unit/integration commands.
   - `### Spec Delta` JSON array: only for rule changes; `before` must exactly match the current Spec.

5. Document-level traceability
   - Maintain Design item/invariant/RISK/Scenario -> TASK -> test or verification mapping (the design traceability matrix plus TASK Source/Scenarios/Tests).
   - Check: every design constraint and failure branch has at least one TASK and verification; every TASK maps to a design goal and verification item; no dangling Scenario/Spec-Ref; dependencies are acyclic; no hidden design decision lives only in a TASK description.

6. Task document self-check (fix before stopping)
   - Can every TASK be completed and verified independently?
   - Are interfaces and contract boundaries between TASKs clear?
   - Does every important failure branch have a test or an explicit reason it is not automated?
   - Are migration/backfill/rollback tasks ordered correctly?
   - Is there a mega TASK mixing protocol, migration and core logic?
   - Is every Spec Delta exact and applicable against the current Spec?
   - Is any unresolved design question hidden?

7. Output for review
   - Read `.code-flow/templates/task.md`. Write exactly one task document:

```text
.code-flow/tasks/<date>/<requirement>/<requirement>.md
```

   - Start with JSON frontmatter naming the requirement:

```markdown
---
{"version":1,"requirement":"<requirement>"}
---
```

   - Inside it create `## TASK-NNN` sections using the template shape (Description fields, Tests, Checklist, Spec Delta).
   - `### Spec Delta` schema (copy the shape from `.code-flow/templates/task.md`):

```json
[
  { "id": "DELTA-001", "op": "add", "target": "cli/runtime", "rule": "完整规则", "evidence": "依据" },
  { "id": "DELTA-002", "op": "update", "target": "cli/runtime", "ref": "RULE-001", "before": "当前规则全文", "rule": "新规则", "evidence": "依据" },
  { "id": "DELTA-003", "op": "remove", "target": "cli/runtime", "ref": "RULE-002", "before": "当前规则全文", "evidence": "依据" }
]
```

   - `target` is the Spec path relative to `.code-flow/specs`; add needs `rule` + `evidence`; update/remove also need `ref` + exact `before`; IDs are unique inside the TASK; applied payloads are immutable.
   - Do not create one file per Task. Do not create a centralized acceptance registry. Do not run old scenario, quality or stage-gate commands. Verify the result with `code-flow task status --json`.
   - Ask the user to review and confirm: TASK boundaries and dependency order, coverage of design constraints/failure matrix, strictness of verification, Spec Delta and Out of Scope.

Stop after writing the task document. Do not implement or run `cf-task:start` until the user explicitly confirms.
