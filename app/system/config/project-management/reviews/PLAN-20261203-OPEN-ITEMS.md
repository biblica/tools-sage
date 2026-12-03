# Plan for the open items of the 2026-12-02 review (written 2026-12-03)

Milestone `MS-REVIEW-20261202`. Scope: the five items the 2026-12-03 summary left for the Product Owner.
Each section states the facts checked on 2026-12-03, a recommendation, the steps, and what it costs.
Accepted by the PO 2026-12-03 ("accept the plan, commit and push"), with each recommendation taken. Index: [README](README.md).

## 1. Commit split for the uncommitted review work

Recommendation: four commits, each carrying its own ledger entry, in this order.

| # | Commit | Contents |
|---|---|---|
| 1 | `fix(codex): seal governed calls; run open-schema calls without --output-schema` | `executors/base.py`, `executors/codex_cli.py`, their tests, `WINDOWS-CODEX-EXECUTION-AUDIT.md`; `IMP-20261202-001` and the SQS-1 entry |
| 2 | `refactor(prompts): render every model brief through act_render.py` | `act_render.py`, `act_tasks.py`, `stc_tasks.py`, `numbers/model_tasks.py`, their tests; `IMP-20261202-002` to `-004` |
| 3 | `fix(sqs): evaluation packs built from LLM-built seeds` | `services/sqs` pack builder, seeds, the 40 revision-2 packs, test oracle and tests; the SQS-2 entry |
| 4 | `docs(review): module review reports and plan` | `reviews/`, `MILESTONES.md`, root `TODO.md` pointer, PM README, install manifest |

Before committing: run the full SAGE suite with `PYTHONDONTWRITEBYTECODE=1` and the SQS suite in
`services/sqs/.venv`, and confirm `git status` shows nothing under `project-management/private/`
(git-ignored) and no NIV text (the repository is public). The branch is `main`; per project practice a
commit lands only when the PO says so.

## 2. The two documentation-test failures that predate the review

Status: DONE 2026-12-03 (`IMP-20261203-003`).

Facts: `tests/test_documentation_contracts.py` fails on `main` since `638e332` because
`docs/PCC-CHEAT-SHEET.md` is not in the docs-root allowlist, while the other Operator cheat sheets are.
The procedure-docstring test also scans the git-ignored `project-management/private/` folder, so it
fails on any machine that keeps a private script there (today `private/bic-experiment/drive.py`); the
install-manifest test already skips that folder.

Recommendation and steps (one small commit, no decision beyond "yes"):

1. Add `PCC-CHEAT-SHEET.md` to the allowlist in `test_documentation_root_contains_only_simple_operator_material`.
2. Skip `system/config/project-management/private/` in the procedure-docstring test, the same way
   `tests/test_package.py` does.

## 3. NCA-1: does a number in an officer's title count?

Status: DONE 2026-12-03 (`IMP-20261203-005`), option A narrowed (PO decision 2026-12-03, after the correction below). Corrected 2026-12-03 before implementing: The facts below missed the OL layer, which is what NCA compares against. Since `395ceb5` (2026-10-20) the OL index already follows rule 12: the builder drops a number after construct שַׂר as a unit title, and the pinned package drops 13 title values at load time (`numbers/reference.py` `_VALUE_ERRATA`). Only the English builder counts "captain of fifty". The table row 2, 50 matches the OL index too, where the 50 is "their fifties" (the men), not the title. So option B changes the OL index and re-opens the release-gate misreads that change fixed. Corrected recommendation: **option A, narrowed** — keep rule 12; make the table row say the 50 is "their fifties"; and have the English builder skip a title number, so the English (NIV) layer agrees with the OL layer. That builder change needs the English layer rebuilt or given a load-time erratum like the OL one. See [NCA](NCA.md).

Facts, re-checked 2026-12-03 with `numbers/index_build/english.py` `scan`:

| Text | Convention rule 12 | Example table | English index builder |
|---|---|---|---|
| "a captain of fifty" | not counted | — | 50 |
| "a commander of a thousand" | not counted (named in the rule) | — | 1000 |
| "two captains of fifty with their fifties" | 2 | 2, 50 | 2, 50 ("fifties" excluded as an indefinite plural) |
| "commanders of thousands and of hundreds" | not counted | not counted | not counted |

The model receives rule 12 and the table, which disagree, and SAGE's index follows the table.

Options:

- **A. Titles are not counted (rule 12 as written).** Change the table row to 2, change the English builder
  (and check the OL builder) to skip singular title numbers, and rebuild the bundled index.
  Consequence: if a translation turns "captain of fifty" into "captain of a hundred", NCA does not see it.
- **B. Title numbers count (recommended).** Rewrite rule 12: a number written in a title counts at its
  value ("captain of fifty" is 50; "two captains of fifty" is 2, 50); indefinite plurals stay uncounted
  under rule 11 ("commanders of thousands"); a one-word title with no separate numeral ("centurion",
  "сотник") is not counted. The table and the builder already agree with this, so the index does not change.
  Consequence: a translation that renders the title without its number ("officer") gives a
  `NUMBERS_DIFFER` review item, never a FAIL (`IMP-20261026-001`), which fits "operator quality first".

Steps for B: edit rule 12 in `COUNTING-CONVENTION.md`; bump the NCA task version
(`nca-extraction-3.0` to `3.1`, since the model input changes); add builder tests for the four rows above;
replay the saved release-gate data. Cost: the convention is in NCA's phase contract, so any open NCA Run
stops with `NCA_MODEL_ROUTE_CHANGED` (an integrity guard): close open NCA Runs first. Bundle this with
the NCA-2 Skill edit (section 5) so the contract changes once.

## 4. Master prompts

Status: decision recorded 2026-12-03 in the private report (retired for full-Bible comparison; no one-book rewrite started).

The findings and the recommendation are in the git-ignored
`private/reviews/2026-12-02-MASTER-PROMPTS.md`; the plan is recorded there too, so this public file
names only the decision: retire the master prompts for full-Bible comparison (SAGE RTC and STC already
align, bound, and route the evidence), or keep a one-book chat version after the fixes listed there.

## 5. Skill text that describes a file-reading agent (RTC-1, STC-2, NCA-2)

Status: RTC-1 and STC-2 DONE 2026-12-03 (`IMP-20261203-004`); NCA-2 DONE with item 3 (`IMP-20261203-005`).

Facts checked 2026-12-03: this machine holds no model-qualification receipts
(the machine-local `model-qualification` receipt folder does not exist) and `config/model-qualification-seeds.json` lists no routes, so
every route runs as `PROVISIONAL_UNQUALIFIED`. Editing a `SKILL.md` therefore invalidates no
qualification evidence today; once receipts exist, a changed Skill hash makes them stale, and stale
evidence blocks the route (`model-policy.yml` `stale_evidence_effect: BLOCK`). Now is the cheapest moment.

Recommendation: rewrite the three Skills now, following the 2026-10-22 BIC pattern (`IMP-20261022-002`):

1. Say plainly that the Skill is a controller-only governance input and is never sent to the model.
2. Name what the model does receive: the `act_render.py` Process brief (RTC, STC) or the NCA phase
   instruction plus the two pinned contracts (NCA), and require the Skill to stay consistent with it.
3. Remove "Execute only the sealed task described by `task-manifest.json` and `ACT.md`", "Read every
   listed Skill reference" and similar file-reading wording; fix the matching line in
   `skills/global/README.md` (the controller hashes those files; it does not route them).
4. Update the pinned hashes in `config/skills.json` and NCA's phase-contract manifest, and add a test per
   Skill that it names its model-facing source.

Cost: open RTC or STC tasks fail `ACT_INPUT_STALE` and open NCA Runs stop (integrity guards), so make the
change when no Run is open. No model input changes for RTC and STC; NCA's model input changes only if
section 3 option B is taken at the same time.
