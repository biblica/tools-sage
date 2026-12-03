# Execution interruptions, blocks, retries, and reports

SAGE v0.02b1 reserves `BLOCKED` for the narrow case where the exact requested operation cannot safely proceed. Recoverable provider/task conditions use narrower dispositions and are persisted as execution evidence.

## Dispositions

- `INPUT_REQUIRED` — operator/configuration input is needed before the affected operation can proceed.
- `READY_WITH_ACTIONS` — advisory/action exists but execution may continue.
- `TASK_PAUSED` — provider/network/timeout interruption; retry the same sealed task.
- `TASK_OUTPUT_REJECTED` — provider output failed validation; archive the rejected attempt and retry the same sealed task.
- `STALE` — governed input/fingerprint changed; rebuild only the affected stage/task.
- `BLOCKED` — exact scope/stage/commit cannot safely proceed after deterministic validation.
- `ERROR` — unexpected software/runtime defect requiring developer review.

## Persistent evidence

Run-local execution events are append-only in `runs/<run-id>/diagnostics/EXECUTION-EVENTS.jsonl`. A deterministic human projection is written to the same Run `diagnostics/BLOCK-REPORT.md`. Final RTC/STC reports include execution interruptions/blocks/advisories alongside findings. Event details are bounded and credential-like keys are redacted.

## Retry policy

Provider execution failures pause the current task rather than invalidate the Run. Invalid provider output is moved to `tasks/<task-id>/attempts/attempt-NNN-rejected-*/` with a hash-bearing receipt; the sealed task inputs remain unchanged and the task can be executed again. Aggregate coverage/finalization inconsistencies remain Run-level blocks.

## Exception reports: content never stops a Run

Content and recoverable problems become exception reports; only integrity guards stop a Run. Every stop code is listed in the Run stop catalog (`system/src/sage/data/run-stop-catalog.json`, read by `stop_catalog.py`) with its class: (a) source problem, reported and never stopping; (b) external problem, the Run stops and stays resumable; (c) any other condition, for which the Operator will choose Proceed with "[issue]" or Terminate Run (policy of 2026-12-03, `TODO-20261203-001`; the prompt is not built yet); (n) setup only. A code not in the catalog counts as (c) with no safe Proceed. Each recorded event names its class and who can fix it, and gets the catalog's next action when the raise gives none. The plan runner (partitioned RTC/STC plans and every BIC chain) applies one policy to each failed work-unit attempt:

- **Operator decision at a stop.** When a stop is not external, SAGE asks the Operator. The prompt names the issue and its cause and offers: Proceed with "[issue]" (only where it is safe and built: for a unit whose code is in Proceed family P2, the unit is reported `NOT_ASSESSED` under that code and the Run continues), Terminate Run, or keep the Run open to repair the cause and Continue later. A code with no safe Proceed (P7) never offers Proceed. Terminate Run records `diagnostics/RUN-TERMINATED.json` and an exception record; every remaining unit is reported `NOT_ASSESSED` (code `RUN_TERMINATED`) without being run, the normal aggregation publishes the partial report, and the Run closes with status `TERMINATED` (result `CANCELLED`). BIC leaves TARGET untouched for every unit it did not commit. If nobody is present to answer (input closed), SAGE terminates and the termination record states the open question; it never proceeds on the Operator's behalf. NCA publishes a partial report on Terminate without any model call: batches already accepted are replayed from their checkpoints, every other verse is reported not checked (`RUN_TERMINATED`), and each chapter report says the Run was terminated. A Run executed before this release has no saved route identity and keeps its exception report only (`NCA_TERMINATED_ROUTE_UNKNOWN`). PCC Runs terminate with their exception report only, until they report unfinished work unit by unit. External problems (class b) are reported and the Run stays open; Continue resumes it once the provider is ready.
- **Source problems at task preparation.** BIC prepares each scope's REWRITE and SELF-CHECK task during the Run. If that meets a problem in the project text (a source-problem code in the catalog), the scope is reported `NOT_ASSESSED` (stage `REWRITE task creation` or `SELF_CHECK task creation`), TARGET is left untouched, and the Run goes on with the next scope; with a single scope the Run finishes with its exception report. RTC and STC create every work-unit task at planning, where source problems already leave out only the affected verses; a text edit during a Run meets the stale-input guard first.
- **Catalog first.** An external code stops the Run. A source-text code is reported `NOT_ASSESSED` at once, since retrying deterministic text cannot change the outcome; a model-output code is retried up to three failed attempts, then reported `NOT_ASSESSED`. A class (c) code stops for the Operator decision above; Redo (P3) and auto-repair (P5) codes are first retried up to three failed attempts, unless they are integrity guards. Raises on a Run path name their own code; the generic base codes (`VALIDATION_ERROR`, `CONFIGURATION_ERROR`, `MEMORY_GOVERNANCE_ERROR` and the like) remain only as a fallback and follow the rules below. Model-output validators keep raising the generic code on purpose: the output contract turns it into the workflow's output-defect code, which is retried.
- **Stop** for an integrity code (`INTEGRITY_CODES` in `exception_reports.py`: hashes and fingerprints, stale inputs, task/Job/Project binding, pinned contracts, path safety, corrupt governed or commit state) and for environment conditions that say nothing about content (`INPUT_REQUIRED`, `TASK_PAUSED`: login, provider outage). The Run stays open and resumable.
- **Retry** any other failure automatically, up to three failed attempts per task.
- **Not assessed** after the third failure: SAGE seals the unit with a terminal `NOT_ASSESSED` result (`validation/submission.json` plus `validation/not-assessed.json`) and the Run continues with the next unit.

Each failed attempt is one structured record (tool, Job, Run, task, work unit, stage, coordinates, code, message, severity, effect, attempts, evidence path) in `runs/<run-id>/diagnostics/EXCEPTION-REPORTS.jsonl`. A `NOT_ASSESSED` unit is terminal for plan continuation. Aggregation, STC finalization, composite RTC finalization, and chapter consolidation accept it, report the coordinates as `not_assessed_references`, and derive coverage through `coverage.assess_coverage` (`PARTIAL`, or `NOT_ASSESSED` when nothing was assessed) instead of claiming `COMPLETE`. Every RTC, STC, BIC, and NCA report carries one shared "Exceptions — not assessed" section; a BIC Run also writes `diagnostics/EXCEPTIONS-NOT-ASSESSED.md`. For BIC a unit that cannot be assessed is not rewritten and its TARGET text is left untouched.

## Optional OL

RTC requires WIP + REFERENCE; STC requires WIP plus the testament-appropriate primary OL authority. BIC core execution requires SOURCE + DONOR + TARGET. Original-language resources are conditional: a non-ready GRK/HEB resource produces `READY_WITH_LIMITATIONS` for ordinary RTC/BIC readiness and blocks only an invoked OL-required stage for the applicable testament.

## BIC commit preflight

Before BIC REWRITE/SELF-CHECK provider work, SAGE preflights an existing TARGET against the bounded SOURCE verse shape. Missing TARGET chapters, crossing bridges, incompatible existing verse/bridge shapes, and unsupported new bridged insertions block at `TARGET_COMMIT` before provider cost is incurred. Missing ordinary verses inside an existing chapter remain insertable.
