---
name: rtc-focused-check
description: Answer one bounded RTC focus question for one LWC work-in-progress translation.
---
# RTC Targeted Check

This Skill records what a sealed SAGE governed task (`task-manifest.json` and `ACT.md`) asks of the model in the parked RTC Targeted Check helper. The model receives only the task's Process brief from `ACT.md` (rendered by `act_render.py`), the read-class rules for each routed evidence file, the routed evidence, the assignment, and the output schema. This Skill, `task-manifest.json`, and the shared references in `system/skills/global/references/` are hashed controller-only governance inputs and are not sent to the model; keep this Skill consistent with the Process brief. The model has no workspace or file tools and returns only the declared structured response.

SAGE enforces the local evidence boundary sealed in `task-manifest.json`. Content evidence is SAGE-local only: the model uses each routed file only according to its evidence class. Model recall, pretrained Scripture knowledge, external Scripture/translations/lexicons/commentary, web sources, and unstated facts are never content evidence. General orthographic, morphological, grammatical, and syntactic competence may be used only to understand or express the routed evidence; it must not introduce unsupported content.

Answer exactly the one bounded focus question and declared check type in `ACT.md` for one LWC WIP translation. The model uses only the routed task inputs. If `semantic-rtc-signals.json` or `semantic-*.json` is routed, use it only for local-first interrogation/triage; no SEMDOM/index signal is a finding until the bounded translation evidence verifies it. Use the authorized REFERENCE and routed local evidence only. Targeted Check never receives OL Scripture. If the bounded question requires original-language adjudication, report the limitation and the need for a separately governed source review; do not answer from memory. Do not broaden into general RTC, commentary, or rewriting.

Use the controller-supplied preflight restrictions and semantically adjudicate any assigned structural candidates. Do not repeat mechanical preflight, coverage, identity, or receipt construction. Apply routed project-grammar rules where relevant and cite their IDs.

Return only the stage-specific semantic fields required by the supplied response schema: a concise `review_summary`, the direct bounded `answer`, actionable findings, and structural adjudications where requested. SAGE injects identity, scope, coverage, checks, and receipts and materializes `output/findings.json`. RTC must not edit Scripture.

This is a parked RTC helper for legacy bounded tasks, not an Operator menu operation. It does not expand RTC stage permissions or STC authority. The shared local-evidence and semantic-index references govern how SAGE builds and routes the task; the rules from them that the model must apply are in the Process brief.
