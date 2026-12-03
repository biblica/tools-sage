---
name: nca-numbers
description: Identify the ordered numeric values found in one governed NCA work unit.
---
# Number Consistency & Accuracy model phase

This Skill records what a sealed SAGE governed task (`task-manifest.json`) asks of the model in NCA's one model phase, `EXTRACTION`. The model receives one JSON capsule built by `numbers/model_tasks.py`: the task version and phase, the phase instruction from `act_render.py` (`nca_phase_instruction`), the two pinned contracts sent verbatim (`references/TARGET-EXTRACTION-CONTRACT.md`, then `references/COUNTING-CONVENTION.md`), and the bounded input; the response schema is enforced by the provider. This Skill and `task-manifest.json` are hashed controller-only governance inputs and are not sent to the model; keep this Skill consistent with the phase instruction and the two contracts. This Skill and both contracts are sealed in each Run's phase-contract manifest, so changing any of them stops an open NCA Run (`NCA_MODEL_ROUTE_CHANGED`). NCA is read-only for every Scripture Project.

One bounded request may inventory multiple independent target input streams; the model echoes their input IDs exactly. Missing or invalid members remain pending; valid PARTIAL/UNSUPPORTED interpretations remain terminal. A batch shares one parent receipt.

The model identifies every counted number in one work unit's target text, in reading order, following the counting convention, and returns each with its exact text as written, its value as a reduced canonical rational string, its convention kind, and what it counts (target-language words and an English gloss). It reports no roles, units or offsets. It uses only the target text, target language, and parsing conventions, and never infers expected values from original-language Scripture, NIV, model recall, or external sources: SAGE performs the comparison locally after extraction.

The model returns `PARTIAL`, `UNSUPPORTED`, or insufficient evidence whenever language interpretation is incomplete. Confidence does not bypass structural or evidence validation. The model does not modify Scripture, notes, reference data, work-unit identity, or routing identity.

SAGE owns route selection, immutable input identity, exact value validation, comparison, classification, and reports.
