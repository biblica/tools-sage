# PCC review report

Module: Phrase Consistency Checker (PCC). Index and status legend: [README](README.md).

## 2026-12-03 — prompts, ACT sheets and Skills vs Claude Code 2.1.335 and Codex 0.173.0

Milestone `MS-REVIEW-20261202`. State: reviewed; nothing model-facing exists yet.

### What a PCC model receives (verified)

Nothing. Every PCC step on the deterministic path is local and calls no model (`pcc/__init__.py`):
the aligner (`pcc/align.py`) is a statistical word-alignment model trained on the texts, not an LLM.
There is no PCC Skill under `system/skills/`, no ACT sheet, and no provider call anywhere in
`src/sage/pcc/` or `tools/evaluate_pcc_senses.py`. The two planned LLM uses are still open in
`TODO-20261102-001`: P5b-5a (Key Concepts package) and the PC11/PC12 false-alarm rates (two-LLM judging).

### Findings

| ID | Status | Finding |
|---|---|---|
| PCC-1 | ACCEPTED (PO 2026-12-03; rule recorded in `TODO-20261102-001`) | **Plan for the first PCC model call.** When P5b-5a or the PC11/PC12 judging is built, route it through the governed path (`llm_tasks._prompt`, sealed provider call, schema-bound output) with its brief rendered by `act_render.py` (PO direction 2026-12-02), not through a separate prompt builder like NCA's. Two-LLM judging needs two provider families; SQS can supply Claude and Codex, but see SQS-1 (the Codex channel currently fails on SQS calls). Per the no-hand-labelling rule, measure the judges against tagged data (the BSB tables `tools/evaluate_pcc_senses.py` already uses) or synthetic injection. |
