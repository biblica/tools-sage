# RTC review report

Module: Reference Text Comparison (RTC) — the composite RTC workflow and the parked RTC helpers
(Targeted Check `rtc-focused-check`, Original-Language Review `rtc-original-language-review`).
Index and status legend: [README](README.md).

## 2026-12-02 — prompts, ACT sheets and Skills vs Claude Code 2.1.334 and Codex 0.173.0

Milestone `MS-REVIEW-20261202`. State: Skill text reviewed; the RTC Process brief was checked for what
reaches the model but not yet reviewed line by line for quality.

### What the RTC model receives (verified)

RTC stage tasks are created by `rtc_tasks.py` through `create_act_task`, which writes the ACT sheet in
`act_tasks.py` (around line 2440) with a `## Process brief` section filled by
`act_render.py` `process_brief_lines`, branch `operation == "rtc"` (line 59). Only that section reaches
the model (`llm_tasks.py` `_act_control_capsule`, line 942). Verified 2026-12-02 by building a real RTC
Job, Run and composite plan with the test fixtures (`tests/test_primary_analysis_jobs.py` setup): the
first stage task was `REFERENCE_TEXT_COMPARISON`, its ACT had a Process brief, and the model capsule
was the two narrative-language lines plus steps 1-10 of that branch. The assignment JSON adds
`rtc_policy` (`checks`, `usfm_contexts`) and the deterministic candidates. Since `IMP-20261202-003`
the brief is rendered by `act_render.process_brief_section` and also carries the structural issues and
a line naming the context-only coordinates when a work unit has them (GP-4).

`skills/rtc/SKILL.md`, the helper Skills, and `skills/global/references/*` are controller-only
governance inputs: hashed, listed in ACT.md as "controller-only", never sent to the model.

### Findings

| ID | Status | Finding |
|---|---|---|
| RTC-1 | DONE (`IMP-20261203-004`) | **Skill text describes an agent that reads files.** (Editing a `SKILL.md` changes the hash model qualification is bound to, so affected route qualifications need re-running.) `skills/rtc/SKILL.md`, `skills/rtc-focused-check/SKILL.md` and `skills/rtc-original-language-review/SKILL.md` open with "Execute only the sealed SAGE governed task described by `task-manifest.json` and `ACT.md`" and "Enforce the LOCAL EVIDENCE BOUNDARY in `task-manifest.json`"; the helpers add "Read every listed Skill reference". The model sees none of these files, and has no tools to read them. `skills/global/README.md` says the controller "validates and routes those files in each sealed task"; it only hashes them. The 2026-10-22 BIC review already rewrote the BIC Skills to say plainly what the model receives (`IMP-20261022-002`); the RTC Skills should follow that pattern. Changing a `SKILL.md` changes its pinned hash in `config/skills.json`. |
| RTC-2 | ACCEPTED (`TODO-20261203-003`) | **The RTC Skill and the RTC brief disagree on what the model looks for.** `SKILL.md` says that in `REFERENCE_TEXT_COMPARISON` the model should "search openly only for meaning, quotation, and participant-reference issues". That sentence is not in the brief and reaches no model. The brief instead says "Perform only the RTC checks enabled in the sealed rtc_policy", and the default policy (`rtc_policy.py` `DEFAULT_CHECKS`) enables `structure_completeness`, `translation_meaning`, `language_readability` and `consistency`. The model receives those four only as keys with `true`/`false` values, with no definition of what each check covers. Decide which governs, then either put the narrower open-search rule in the brief or remove it from the Skill, and give the model one line per enabled check. **Decided 2026-12-03 (PO):** the policy checks govern; the brief defines each finding category on its own line under its check, with a "Not checked in this Run" line and a precedence order; `QUOTATION` and `PARTICIPANT_REFERENCE` move to `translation_meaning`; new `READABILITY` category (no rule needed); `OTHER` kept, only when nothing fits, flagged as uncategorised; apply now. |

| RTC-3 | DONE (`IMP-20261202-003`) | **The parked helpers never sent the focus question.** Targeted Check and OL Review tasks put the question in ACT.md as `- Focus: …` and `- Check type: …` above the Process brief, so the capsule dropped them, and the assignment JSON (`llm_tasks.py` `_assignment`) has no focus field. The model was told to "answer the one focus question only" but never saw the question. Both briefs now open with `Focus question: …` (and `Check type: …` for the Targeted Check); `tests/test_cardinality.py` checks the capsule of a real task of each kind. The helpers stay parked. |

### Not reviewed yet

- Line-by-line quality of the RTC brief branches (`STRUCTURAL_ADJUDICATION`, `REFERENCE_TEXT_COMPARISON`,
  `SELECTIVE_OL_ADJUDICATION`) and the RTC findings schema descriptions.
- The Targeted Check and OL Review briefs (`act_render.py` `operation == "focused"` and the final
  `else` branch); both helpers are parked.
