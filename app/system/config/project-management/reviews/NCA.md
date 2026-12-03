# NCA review report

Module: Number Consistency & Accuracy (NCA) — the model extraction phase. Index and status legend:
[README](README.md).

## 2026-12-02 — extraction prompt and contracts vs Claude Code 2.1.334 and Codex 0.173.0

Milestone `MS-REVIEW-20261202`. State: extraction prompt and both model-facing contracts reviewed.

### What the NCA model receives (verified)

NCA builds its own prompt (`numbers/model_tasks.py` `_prompt`, line 314), not the shared governed
prompt: one JSON object with the task version, Skill ID, phase, a one-paragraph instruction, the full
text of `skills/nca-numbers/references/TARGET-EXTRACTION-CONTRACT.md` and `COUNTING-CONVENTION.md`
(`SKILL_CONTRACT_FILES`, line 49), and the work units last. Fixed fields come first, so the prefix is
stable across batches and cacheable. `SKILL.md` itself is not sent.

### Findings

| ID | Status | Finding |
|---|---|---|
| NCA-1 | DONE (`IMP-20261203-005`) | **The counting convention contradicts itself on title numbers.** Rule 12 (`COUNTING-CONVENTION.md` line 65) says a number naming a unit in a title is not counted ("captain of fifty") and that "two captains of fifty" is 2. The example table (line 94) gives "two captains of fifty with their fifties" as 2, 50. SAGE's English index builder agrees with the table, not the rule: `numbers/index_build/english.py` `scan` returns 50 for "captain of fifty" and 2, 50 for "two captains of fifty" (checked 2026-12-02), while it excludes "commanders of thousands and commanders of hundreds". The convention promises that SAGE's data and the model count the same way, and the model receives both versions. Decide whether a singular title number ("captain of fifty") counts; then align rule 12, the example table, and the English and OL index builders, and rebuild the index if the builder changes. **Correction 2026-12-03 (before implementing option B):** the comparison authority is the OL layer of the number index, and it already follows rule 12. Since `395ceb5` (2026-10-20, from release-gate misreads, `TODO-20261018-001`) the OL builder drops every number after construct שַׂר as `UNIT_TITLE`, and the pinned package gets a load-time erratum dropping 13 title values (`numbers/reference.py` `_VALUE_ERRATA`: e.g. EXO 18:21, DEU 1:15, 2KI 1:9 expression 1). Only the English builder counts "captain of fifty". The table row "two captains of fifty with their fifties" = 2, 50 also agrees with the OL index (2KI 1:14 keeps 2 and the 50 of וְאֶת־חֲמִשֵּׁיהֶם "their fifties", the men), though the table does not say which 50 it means. So option B is not "no index change": it would revert the 2026-10-20 OL fix and re-open those misreads. The fact behind the accepted recommendation was wrong; back to the PO. **Decided 2026-12-03:** option A narrowed (PO). Rule 12 kept and clarified; the English builder excludes title numbers like the OL builder; NIV erratum for ISA 3:3, the only NIV value that changed. |
| NCA-2 | DONE (`IMP-20261203-005`, with NCA-1) | **Skill text describes an agent that reads files.** `skills/nca-numbers/SKILL.md` says to "Execute only the named phase of the sealed SAGE governed task described by `task-manifest.json`". The model sees neither file; it receives the two reference contracts. Same remedy as RTC-1. Low priority: the model-facing contracts are accurate apart from NCA-1. NCA checks the `SKILL.md` hash against the Run's phase contract (`nca.py`), so an edit also needs the qualification and contract pins refreshed. |
| NCA-3 | DONE (`IMP-20261202-004`) | **NCA's model instruction lived outside `act_render.py`.** PO direction 2026-12-02 puts every module's model brief in `act_render.py`. NCA has no ACT sheet, so the PO decided 2026-12-02 to move only the one-paragraph EXTRACTION instruction (`act_render.nca_phase_instruction`) and keep the two contracts as pinned files sent verbatim. The wording is unchanged: `tests/test_act_render.py` pins its SHA-256 from before the move, and `tests/numbers/test_model_tasks.py` checks the real prompt carries it. The model receives the same bytes, so the task version (`nca-extraction-3.0`), prompt caching and qualification are unaffected. |
| NCA-4 | ACCEPTED (`TODO-20261203-002`) | **Named groups ("the Three", "the Thirty") are not in the convention.** Found 2026-12-03 while doing NCA-1. Both index layers mostly count them (2SA 23:18 and 1CH 11:20: OL and NIV 3, 300, 3; 1CH 12:4: 30, 30), but the layers differ in 2SA 23:8 and 1CH 12:18 (NIV only), the convention names no such case, and the 2026-10-20 held-out gate scored a model that counted them as a misread (`TODO-20261018-001`). Decide whether a named group counts, state it in the convention, and align both layers. **Decided 2026-12-03 (PO):** named groups count at their number. |
