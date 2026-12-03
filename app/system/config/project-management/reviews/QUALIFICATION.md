# Model qualification review report

Module: the sealed model-qualification suites (`system/evaluations/model-routing-alpha1/*`, the
`legacy-saw` copies) and the evaluation prompt (`model_evaluation.py` `_case_prompt`, line 26).
Index and status legend: [README](README.md).

## 2026-12-02 — evaluation ACT sheets vs Claude Code 2.1.334 and Codex 0.173.0

Milestone `MS-REVIEW-20261202`. State: reviewed.

### What an evaluated model receives (verified)

`_case_prompt` (prompt version `SAGE_EVAL_PROMPT_2`) sends the case's ACT.md text, the sealed manifest
identity, a response contract (decision vocabulary, finding IDs, prohibited actions), the synthetic
input text, and the repetition number. Each case ACT.md is four to six lines.

### Findings

| ID | Status | Finding |
|---|---|---|
| QUAL-1 | ACCEPTED (`TODO-20261203-007`, replaced by the QUAL-2 rebuild) | **The case ACT sheets point at things the model never gets.** Every case ACT begins "Use only input.fixture.txt and the registered Skill contract." The prompt inlines the input under "SYNTHETIC SEALED INPUT" without naming the file, and sends no Skill contract at all. |
| QUAL-2 | ACCEPTED (`TODO-20261203-007`, rebuild) | **The suites test response format, not the Skill.** The synthetic inputs state the expected decision outright (STC `seeded-correspondence`: "\rem SEEDED material contrast requires the declared positive decision"), and no case passes through the production prompt builder (`llm_tasks.py` `_prompt`) or a production ACT brief. A route can qualify without ever showing it can perform RTC, STC, BIC or NCA work. Under the no-hand-labelling rule, a stronger suite would build cases through the production prompt from real verse pairs with deterministically planted differences (omission, addition, polarity, participant swap, number change) and score the findings against the plants. |
