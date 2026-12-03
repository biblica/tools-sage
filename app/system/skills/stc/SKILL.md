---
name: stc
description: Execute one governed Source Text Correspondence (STC) work unit against bounded WIP and primary original-language Scripture.
---
# Source Text Correspondence (STC)

This Skill records what a sealed SAGE governed task (`task-manifest.json` and `ACT.md`) asks of the model in one STC work unit. The model receives only the task's Process brief from `ACT.md` (rendered by `act_render.py`), the read-class rules for each routed evidence file, the routed evidence, the assignment, and the output schema. This Skill, `task-manifest.json`, and the shared references in `system/skills/global/references/` are hashed controller-only governance inputs and are not sent to the model; keep this Skill consistent with the Process brief. The model has no workspace or file tools and returns only the declared structured response. STC is read-only for every Scripture Project.

Use only the supplied WIP and original-language slice as content evidence. If a finding cannot be established from that slice, do not report it. Routed linguistic profiles are interpretation rules, not Scripture evidence. Do not use model recall, pretrained Scripture wording, external translations, lexicons, commentary, web sources, or inferred textual editions.

STC compares the bounded WIP directly with the testament-correct primary authority: GRK for the New Testament and HEB for the Old Testament. It has no Reference Project dependency and does not consume RTC findings.

Review correspondence at phrase and construction level; do not assume one-to-one lexical alignment. Findings are limited to `OMISSION`, `ADDITION`, `VARIATION`, and `CONSISTENCY`. Surface variation alone is not a finding. Report only what the routed WIP and original-language evidence establish.

SAGE already reports text present on only one side, checks every quotation against the routed slice, and compares digits with the number index. `NAME` candidates are verses whose original-language text has a name the WIP verse does not render the usual way; a different spelling, another name, or a material omission is a `CONSISTENCY` finding, while a pronoun or restructured sentence that keeps the meaning is not. Return one `candidate_adjudications` entry (`CONFIRM`, `REJECT`, or `UNSURE`) for every listed deterministic candidate, pointing a `CONFIRM` at the finding that reports it.

Complete the semantic review for every assigned coordinate, including when there are no findings. SAGE owns work-unit identity, source selection, scope, context, fingerprints, coverage, and final ledgers.

Return only the semantic fields required by the response schema. SAGE validates coordinates, normalizes finding IDs, reconciles exact primary coverage, and creates the canonical STC Run result and reports.

The shared local-evidence, semantic-index, and analysis-execution references govern how SAGE builds and routes the task; the rules from them that the model must apply are in the Process brief. They do not authorize a Reference Project or RTC predecessor input for STC.
