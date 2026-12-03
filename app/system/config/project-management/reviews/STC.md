# STC review report

Module: Source Text Correspondence (STC). Index and status legend: [README](README.md).

## 2026-12-02 — prompts, ACT sheets and Skills vs Claude Code 2.1.334 and Codex 0.173.0

Milestone `MS-REVIEW-20261202`. State: reviewed for what reaches the model.

### What the STC model receives after STC-3 (verified 2026-12-02)

The STC ACT sheet now has a `## Process brief` section rendered by `act_render.py`
(`process_brief_section` plus the `operation == "stc"` branch of `process_brief_lines`), and only that
section reaches the model. It holds the narrative-language line, an opening line naming the WIP and the
primary OL authority, the 15 STC rules (same wording as before, now numbered), a line naming the
context-only coordinates when the work unit has any (STC-4), and any structural issues as a
`### Structural issues` subsection. The identity header, `## Allowed model reads` and
`## Allowed writes` stay in ACT.md as the audit record and are no longer sent. Tasks sealed before this
change keep their old ACT, whose whole text still reaches the model.

### What the STC model received before STC-3

STC did not use `act_render.py`. `create_act_task` hands every STC task to
`stc_tasks.py` `_create_stc_task` (`act_tasks.py` line 855), which writes its own ACT sheet
(`stc_tasks.py` around line 594) with `## Evidence` and `## Task` sections holding the STC rules:
phrase-level correspondence, the four finding types, verbatim WIP and OL quotations, no restating of
one-sided text gaps, the `NAME` candidate rule, verse-length outliers, numeric candidates, and
`ol_words` for the MACULA check. That ACT has no `## Process brief` heading, so
`llm_tasks.py` `_act_control_capsule` sends the whole ACT sheet to the model. The assignment JSON adds
`wip_to_original_language_verses`, `original_language_missing_for`, `verse_length_outliers` and
`numeric_candidates`. `tests/test_stc_task.py` checks that the STC ACT routes only WIP and OL evidence
and never names a Reference Project.

### Findings

| ID | Status | Finding |
|---|---|---|
| STC-1 | RETRACTED | **"STC tasks get the Original-Language Review brief."** Reported in the first 2026-12-02 summary from calling `act_render.process_brief_lines(operation="stc")` directly, which falls through to the OL-review branch. That function is never called for STC; see above. No change was needed. |
| STC-2 | DONE (`IMP-20261203-004`) | **Skill text describes an agent that reads files.** `skills/stc/SKILL.md` opens with "Execute only the sealed SAGE governed task described by `task-manifest.json` and `ACT.md`" and ends "The routed global evidence, semantic-index, and read-only analysis execution contracts apply"; those contracts are hashed controller-only inputs and are not routed to the model. Same remedy as RTC-1 (follow the 2026-10-22 BIC Skill pattern; the Skill can now say the model receives the act_render Process brief). Its rules otherwise match the STC brief. Editing `SKILL.md` changes the hash that model qualification is bound to (`skill_routing.skill_contract_sha256`), so existing STC route qualifications would need re-running. |
| STC-3 | DONE (`IMP-20261202-002`) | **STC built its model brief outside `act_render.py`.** PO direction 2026-12-02: every module's model brief comes from `act_render.py`, starting with STC. `stc_tasks.py` now renders its Process brief through `act_render.process_brief_section` and the new STC branch of `process_brief_lines`. The model gets the same STC rules as before, plus the structural issues; it no longer gets the file-path lists. No `SKILL.md` changed, so qualification evidence is unaffected. Tests: `tests/test_act_render.py` (new) and new capsule assertions in `tests/test_stc_task.py`. |
| STC-4 | DONE (`IMP-20261202-003`) | **The STC model was not told which verses are context only.** Found during the RTC retool. STC packets are plain SFM with the planner's boundary context verses mixed in unlabelled, the STC rules never mention context, and `findings.py` rejects a finding on a context-only coordinate. The model could only infer the primary verses from `expected_references` in the assignment JSON. The brief now ends with "Context-only coordinates (read them to interpret the assigned verses; report no finding or OL request on them): …"; `tests/test_stc_task.py` checks it on a real task whose packet carries a context verse. |
