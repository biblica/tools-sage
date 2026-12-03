# SAGE Module Review Reports

One living report per SAGE module. Each review pass adds a dated section to the report of every
module it covers, newest first, and updates the status table below. A finding keeps its ID for its
whole life; when it is fixed, retracted, or moved into the [TODO](../TODO.md) ledger, its status
changes in place rather than being deleted. Accepted work is still tracked only in
[TODO](../TODO.md) and [Implemented Updates](../IMPLEMENTED-UPDATES.md); these reports hold the
review evidence and the findings that are not yet accepted.

Finding statuses: `OPEN` (reported, not yet accepted), `ACCEPTED` (in TODO), `DONE` (verified, with
its IMP entry), `RETRACTED` (the finding was wrong; the report says why), `PO DECISION` (needs a
Product Owner decision before work can start), `NO ACTION` (recorded, deliberately not changed).

## Current review: LLM prompts, ACT sheets and Skills (milestone `MS-REVIEW-20261202`)

Started 2026-12-02. Question: are SAGE's model-facing prompts, ACT sheets and Skills fit for the
current Claude Code and Codex CLIs? PO direction 2026-12-02: every module's model brief is rendered by
`act_render.py`, one module at a time (all done 2026-12-02: STC, RTC, BIC and the parked helpers render
their Process brief there; NCA, which has no ACT sheet, takes only its phase instruction from it, see
[NCA](NCA.md)). Installed at the time: Claude Code 2.1.334, Codex CLI 0.172.0
(updated itself to 0.173.0 during the review). The review read the prompt builders and Skills, and
made a few small live probes with SAGE's exact governed flags: one Claude Haiku call and five Codex
calls, each a trivial arithmetic question that also asked the model to list its tools and any extra
context it could see.

What any governed model actually receives (applies to every module): a fixed preamble, the
"Process brief" section of the task's ACT.md (an STC task sealed before 2026-12-02 has no such section
and sends its whole ACT), any
pinned protected contracts, the read-class rules, the routed evidence, an assignment JSON, and the
output schema (`llm_tasks.py` `_prompt`, `_act_control_capsule`). `SKILL.md` files are hashed
controller-only governance inputs and are never sent. Only three Skill reference files reach a model:
NCA's two extraction contracts and BIC's protected rewrite-detail rules.

"Open" counts `OPEN` and `PO DECISION` findings; `NO ACTION` findings are not counted.

| Module | Report | Review state | Open | Done | Retracted |
|---|---|---|---|---|---|
| Providers (Claude Code, Codex) | [PROVIDERS](PROVIDERS.md) | Reviewed 2026-12-02, with live probes; SQS bridge probed 2026-12-03; all open findings accepted 2026-12-03; PRV-6 done | 0 | 2 | 0 |
| Shared governed prompt and ACT sheets | [GOVERNED-PROMPT-AND-ACT](GOVERNED-PROMPT-AND-ACT.md) | Reviewed 2026-12-02; every ACT brief rendered by `act_render.py`; GP-1 to GP-3 accepted 2026-12-03 | 0 | 1 | 0 |
| RTC (incl. parked Targeted Check and OL Review helpers) | [RTC](RTC.md) | Skill text and model capsule checked 2026-12-02; brief rendered by `act_render.py`; Skills rewritten 2026-12-03; RTC-2 done 2026-12-03; brief quality not yet reviewed | 0 | 3 | 0 |
| STC | [STC](STC.md) | Reviewed 2026-12-02; brief moved to `act_render.py`; Skill rewritten 2026-12-03 | 0 | 3 | 1 |
| NCA | [NCA](NCA.md) | Extraction prompt and contracts reviewed 2026-12-02; instruction rendered by `act_render.py`; NCA-1 and NCA-2 done 2026-12-03; NCA-4 done 2026-12-03 | 0 | 4 | 0 |
| BIC | [BIC](BIC.md) | Light pass 2026-12-02 (full review 2026-10-22); brief rendered through `process_brief_section`; BIC-1 accepted for the next re-pin | 0 | 0 | 0 |
| Model qualification (evaluation ACT sheets) | [QUALIFICATION](QUALIFICATION.md) | Reviewed 2026-12-02; QUAL-1/2 accepted 2026-12-03 (suite rebuild) | 0 | 0 | 0 |
| Master prompts (outside the repo) | `private/reviews/2026-12-02-MASTER-PROMPTS.md` | Reviewed 2026-12-02; PO decision 2026-12-03: retired for full-Bible comparison | 7 (only if a one-book version is kept) | 0 | 0 |
| PCC | [PCC](PCC.md) | Reviewed 2026-12-03; no model-facing prompt exists yet; PCC-1 accepted | 0 | 0 | 0 |
| SQS (packs and provider bridge) | [SQS](SQS.md) | Reviewed 2026-12-03, with live calls; SQS-1, -2, -5 fixed; SQS-3 done 2026-12-03 | 0 | 4 | 0 |

Open PO items and the plan for each: [PLAN-20261203-OPEN-ITEMS](PLAN-20261203-OPEN-ITEMS.md).
Run stop policy (`TODO-20261203-001`): inventory of every Run stop path, findings RS-1 to RS-16, Proceed
families and PO questions in [RUN-STOPS-20261203](RUN-STOPS-20261203.md).

The master prompts (`AIprompts/MasterPrompt-*`) are standalone chat prompts kept outside this
repository, so their report lives in the git-ignored `private/` folder.

## Earlier reviews

Earlier reviews were recorded directly in the ledger, without report files: the 2026-10-13 code
review (`MS-REVIEW-20261013`), the 2026-10-14 RTC/STC review (`MS-REVIEW-20261014`), and the
2026-10-22 BIC Skill and prompt review (`MS-REVIEW-20261022`). See [TODO](../TODO.md) and
[Milestones](../MILESTONES.md).
