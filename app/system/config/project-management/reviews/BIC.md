# BIC review report

Module: Bible In Context (BIC) — INSPECT, REWRITE, SELF-CHECK and the conditional OL micro step.
Index and status legend: [README](README.md). BIC had a full Skill and prompt review on 2026-10-22
(milestone `MS-REVIEW-20261022`, recorded in the [TODO](../TODO.md) ledger).

## 2026-12-02 — light pass vs Claude Code 2.1.334 and Codex 0.173.0

Milestone `MS-REVIEW-20261202`. State: light pass only.

### What the BIC model receives (verified)

The shared governed prompt (see [GOVERNED-PROMPT-AND-ACT](GOVERNED-PROMPT-AND-ACT.md)) with the BIC
branches of `act_render.py`; for REWRITE and SELF-CHECK also the two pinned protected contracts,
`skills/bic-rewrite/references/PROTECTED-REWRITE-DETAIL-RULES.md` and
`config/contracts/bic-verb-selection-policy.yml`, sent verbatim and hash-checked
(`llm_tasks.py` `_protected_contracts`). The OL micro step has its own short prompt
(`_bic_ol_micro_prompt`, line 1534). Since the 2026-10-22 review the BIC Skills state plainly that
they are not sent to the model and must stay consistent with the Process brief.

### Findings

| ID | Status | Finding |
|---|---|---|
| BIC-1 | ACCEPTED (`TODO-20261203-008`, next re-pin) | **The protected rewrite contract still describes the source packet as USJ.** `PROTECTED-REWRITE-DETAIL-RULES.md` says the routed source packet is "bounded USJ" and to "read the USJ hierarchy without flattening it", while SAGE routes an SFM projection; `PROTECTED_CONTRACT_SFM_NOTE` (`llm_tasks.py` line 61) tells the model to apply the USJ rules to the SFM. It works, but the model gets a contract plus a correction. Protected contracts change only by an explicit PO re-pin, so fold this into the next re-pin rather than editing the pinned text. |

| BIC-2 | NO ACTION | **The TARGET versification advisory is not in the model brief.** It sits above `## Process brief`, so the model never sees it (GP-4). It appears only on INSPECT tasks, says that writable stages need human versification alignment, and is addressed to the Operator; REWRITE and SELF-CHECK refuse to start until versification is aligned (`BIC_TARGET_VRS_ALIGNMENT_REQUIRED`, an integrity guard). Kept as an Operator note in ACT.md, now marked as such in `act_tasks.py`. |

Since `IMP-20261202-003` the BIC briefs are rendered through `act_render.process_brief_section`, like
every other ACT-based module; their wording is unchanged.

No other issue found in the BIC briefs or the OL micro prompt on this pass.
