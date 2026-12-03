"""Model brief rendering: the ACT.md process brief per operation, and the NCA phase instruction.

Split from act_tasks.py.
"""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from .ol_referrals import is_ol_referral_contract
from .rtc_policy import CATEGORY_CHECKS, DEFAULT_CHECKS, UNCATEGORIZED_CATEGORY

PROCESS_BRIEF_HEADING = "## Process brief"

# NCA has no ACT sheet: its model prompt is one JSON object built in `numbers/model_tasks.py`
# (`_prompt`), holding this instruction, the two pinned extraction contracts sent verbatim, and the
# work units. Only the instruction lives here (PO decision 2026-12-02); the contracts stay pinned files.
# Changing this text changes what the NCA model receives: bump its task version and re-qualify.
_NCA_PHASE_INSTRUCTIONS = {
    "EXTRACTION": (
        "Interpret only the supplied independent target streams. Follow the counting "
        "convention in the skill contract exactly. Identify every counted number, preserving "
        "multiplicity, in reading order; for each return its exact text as written in the "
        "work unit, its value as a reduced canonical rational string, its convention kind, "
        "what it counts in the target language, and an English gloss of that, plus honest "
        "completeness."
    ),
}


def nca_phase_instruction(phase: str) -> str:
    """Return the one-paragraph NCA model instruction for a model phase (only EXTRACTION exists)."""
    return _NCA_PHASE_INSTRUCTIONS[phase]


def process_brief_section(
    *,
    narrative_tag: str,
    steps: Sequence[str],
    structural_issues: Sequence[Mapping[str, Any]] = (),
    context_references: Sequence[str] = (),
) -> list[str]:
    """Return the complete `## Process brief` section of ACT.md.

    This section is the only part of ACT.md a provider receives (`llm_tasks._act_control_capsule`
    stops at the next `## ` heading), so every rule the model must apply belongs in it. Subsections use
    `### ` so they stay inside the capsule.
    """
    lines = [
        PROCESS_BRIEF_HEADING,
        "",
        f"Canonical report narrative MUST use the Job-owned language tag `{narrative_tag}`.",
        "Preserve explicitly supplied source quotations verbatim; keep canonical JSON keys, identifiers, and governed enum values unchanged.",
        "",
        *steps,
    ]
    if context_references:
        lines.extend([
            "",
            "Context-only coordinates (read them to interpret the assigned verses; report no finding or OL "
            "request on them): " + ", ".join(f"`{reference}`" for reference in context_references) + ".",
        ])
    if structural_issues:
        lines.extend([
            "",
            "### Structural issues",
            "",
            "Do not invent wording for source coordinates reported as absent; continue the run using only supplied evidence.",
            *[f"- `{row['reference']}` — {row['message']}" for row in structural_issues],
        ])
    return lines


# One line per RTC finding category (PO 2026-12-03, review RTC-2): what it covers and where it stops.
# Grouped under the rtc_policy check that owns it (`rtc_policy.CATEGORY_CHECKS`); a disabled check's
# categories are not rendered. `{wip}` and `{ref}` are the WIP and Reference Project IDs.
_RTC_CATEGORY_LINES = {
    "STRUCTURE": (
        "a cross-reference (`\\x ... \\x*`), `\\add` or `\\nd` span that is unbalanced, malformed, or at a "
        "different coordinate than in {ref}, within the cross-reference and marker steps below. Not a text gap, "
        "a verse-bridge mapping, or a footnote's origin or text: SAGE decides those in code."
    ),
    "VERSIFICATION": (
        "{wip} content sits under a different verse number than the matching {ref} content and no VRS mapping "
        "in the routed evidence accounts for it. A numbering difference that a VRS mapping explains is not a finding."
    ),
    "MEANING": (
        "at the same coordinates {wip} says something different from {ref}: a proposition, phrase or qualifier "
        "added or left out within a verse; a changed event, state, relation, negation, time, obligation or "
        "possibility; a different participant doing or receiving the action; a wrong sense of a word in "
        "context; a figure of speech rendered so its meaning changes. Compare a verse bridge's whole text with "
        "all corresponding content. Report a number only under the Numbers step. Not a different wording, word "
        "order or degree of explicitness that leaves the meaning unchanged."
    ),
    "QUOTATION": (
        "a direct quotation in {wip} opens or closes at a different word than in {ref}, is attributed to a "
        "different speaker, has an unclosed or extra quotation mark, or uses the wrong nesting level (inner "
        "versus outer marks)."
    ),
    "PARTICIPANT_REFERENCE": (
        "where {ref} makes clear who a pronoun, title or noun phrase refers to, {wip} leaves it unclear (an "
        "ambiguous pronoun, a switch between name and pronoun that loses track of who is meant). If {wip} names "
        "a different participant, report MEANING instead."
    ),
    "GRAMMAR": (
        "a {wip} construction that breaks a rule in the routed {wip} grammar contract. Cite that rule's ID in "
        "`grammar_rule_ids`; a GRAMMAR finding with no cited rule is dropped."
    ),
    "READABILITY": (
        "a {wip} sentence that is grammatical but unclear, ambiguous or unnatural for a reader of {wip}, where "
        "no routed grammar rule applies. Say what makes it hard to read. Action level REVIEW unless the "
        "meaning is at risk."
    ),
    "ORTHOGRAPHY": (
        "a misspelled word, an ordinary word spelled two ways in this work unit, a doubled word, or missing or "
        "wrong sentence punctuation or capitalization. Not quotation marks (QUOTATION) and not proper names "
        "(TERMINOLOGY)."
    ),
    "TERMINOLOGY": (
        "a key term, title, proper name or recurring phrase that {ref} renders the same way at two or more "
        "primary coordinates of this work unit is rendered differently in {wip}, with no reason in the context. "
        "Put every coordinate involved in `target_reference`."
    ),
}
# When an issue fits two categories, the first one in this order wins.
_RTC_CATEGORY_PRECEDENCE = (
    "MEANING", "PARTICIPANT_REFERENCE", "QUOTATION", "TERMINOLOGY", "STRUCTURE",
    "VERSIFICATION", "GRAMMAR", "READABILITY", "ORTHOGRAPHY",
)


def rtc_check_lines(rtc_policy: Mapping[str, Any] | None, *, wip: str, ref: str) -> list[str]:
    """Return the RTC checks step: one line per category of each enabled check, then the disabled ones."""
    checks = {**DEFAULT_CHECKS, **dict((rtc_policy or {}).get("checks") or {})}
    lines = [
        "1. Checks. Report each issue as one finding with exactly one category. SAGE files each category "
        "under one check and drops findings whose check is disabled in this Run.",
    ]
    disabled = [name for name in DEFAULT_CHECKS if not checks.get(name, True)]
    for check in DEFAULT_CHECKS:
        if check in disabled:
            continue
        lines.append(f"   `{check}`:")
        for category, owner in CATEGORY_CHECKS.items():
            if owner == check:
                text = _RTC_CATEGORY_LINES[category].format(wip=f"`{wip}`", ref=f"`{ref}`")
                lines.append(f"   - {category}: {text}")
    lines.append(
        "   Not checked in this Run: "
        + (", ".join(f"`{name}`" for name in disabled) if disabled else "none")
        + ". Report nothing for the categories of a check that is not checked."
    )
    lines.append(
        "2. If an issue fits more than one category, use the first that applies: "
        + ", ".join(_RTC_CATEGORY_PRECEDENCE)
        + ". If that category's check is disabled, do not report the issue under another category. Use "
        f"{UNCATEGORIZED_CATEGORY} only for an issue that fits none of the categories; SAGE reports it as uncategorized."
    )
    return lines


def process_brief_lines(
    *,
    workflow: str,
    operation: str,
    rtc_stage: str | None,
    rtc_policy: Mapping[str, Any] | None,
    ol_referral_contract: str | None,
    output_project_id: str,
    source_project_id: str,
    ol_family: str | None = None,
    focus: str | None = None,
    check_type: str | None = None,
) -> list[str]:
    """Return the numbered process-brief steps for one workflow operation or RTC stage.

    `focus` and `check_type` belong to the parked Targeted Check (`focused`) and OL Review (`ol`)
    helpers; they are rendered here because the brief is the only ACT text the model receives.
    """
    # ACT rendering maintenance boundary: these steps are sealed into ACT.md, whose hash the control record
    # checks at submission; keep the step numbering contiguous within each branch.
    lines: list[str] = []
    if operation == "stc":
        # STC has no Reference Project: source_project_id is the primary OL authority (GRK or HEB).
        authority = f"`{source_project_id}`" + (f" (`{ol_family}`)" if ol_family else "")
        lines.extend([
            f"Execute only this bounded Source Text Correspondence (STC) review of `{output_project_id}` against the primary original-language authority {authority}.",
            "1. Use only the supplied WIP + OL slice as evidence.",
            "2. Do not use ANY information outside that slice to form or support a finding.",
            "3. If a finding cannot be established from the supplied WIP + OL slice, do not report it.",
            "4. The complete routed linguistic profiles govern language, dialect, and historical register but are not Scripture evidence.",
            "5. Do not infer canonical language identity from the text; obey the bound profiles.",
            "6. Compare OL element/phrase/construction with the WIP rendering. Do not assume one-to-one lexical alignment.",
            "7. Report only governed OMISSION, ADDITION, VARIATION, or CONSISTENCY findings established by the bounded evidence.",
            "8. Review every assigned primary coordinate even if there are zero findings.",
            "9. Cite `target_reference` in WIP verse numbering; `wip_to_original_language_verses` lists the WIP verses whose OL verses carry other numbers.",
            "10. Quote `wip_evidence` and `ol_evidence` verbatim from the supplied slice; SAGE checks every quotation against it.",
            "11. SAGE already reports text present on only one side as OMISSION or ADDITION; do not restate those coordinates.",
            "12. Names: a `NAME` candidate is a verse whose original-language text has a name but whose WIP text lacks the WIP's usual rendering of it. Report a CONSISTENCY finding when the name is spelled differently, replaced by another name, or left out so the meaning changes; a pronoun or restructured sentence that keeps the meaning is not a finding.",
            "13. Check each `verse_length_outliers` verse closely for a material omission or addition; its length alone is not a finding.",
            "14. Numbers: `numeric_candidates` compares WIP digits with the number index (see its caveat). Report no number finding for a `MATCH` verse; the NCA tool checks numbers in full.",
            "15. Original-language words: in each finding's `ol_words`, list the original-language words the finding depends on, with their lemma and parse; SAGE checks each against MACULA and marks a finding whose analysis MACULA contradicts as unverified.",
        ])
    # Of the BIC instructions, only this brief and the pinned protected contracts reach the model; the Skill files do not.
    elif workflow == "bic" and operation == "inspect":
        lines.extend([
            "1. Inspect only the bounded SOURCE packet, decontextualized DONOR vocabulary evidence, and routed source-language grammar evidence; routine INSPECT does not route OL Scripture.",
            "2. SOURCE is the sole content and translation authority. DONOR supplies vocabulary only and must not be reconstructed into verse wording, syntax, propositions, or sequence.",
            "3. Existing TARGET Scripture is not input evidence and is not routed. Use approved memory as evidence.",
            "4. Read any routed semantic packet before forming lexical hypotheses. Exact local matches, SEMDOM classes, seed forms, and indexed senses are retrieval evidence only, never translation authority.",
            "5. In each challenge, keep what the routed evidence shows apart from inference and from unresolved uncertainty.",
            "6. Propose a memory record only for a reusable project decision the routed evidence supports, and cite that evidence in `evidence_refs`. A proposal is never approved memory.",
            "7. Record translation challenges and memory proposals in one governed JSON object. Do not draft TARGET Scripture.",
        ])
    elif workflow == "bic" and operation == "rewrite":
        lines.extend([
            "1. Use the committed INSPECT record, SOURCE, decontextualized DONOR vocabulary evidence, applicable approved memory, routed source and target grammar contracts, and the protected contracts.",
            "2. SOURCE is the sole content authority; DONOR may suggest lexical forms only. Never derive content, propositions, participant structure, syntax, or verse wording from DONOR, and never read an existing TARGET as evidence.",
            "3. Produce one bounded USFM candidate with exact coordinate coverage and protected semantic-marker integrity.",
            "4. Use routed semantic packets and approved memory before generating new lexical alternatives, and compare only semantically viable verbs or constructions.",
            "5. For each challenge, record `risk.before_ol` (0-4) and its material trigger codes. Do not request, read, or simulate original-language evidence: at material semantic-risk level 2 or higher with a material trigger, SAGE runs one automatic bounded OL check for that challenge as a separate single-verse question and merges any better candidate itself. Uncommon or formal wording alone is not a trigger.",
            "6. At risk 3 or 4, still complete the candidate with the recommended rendering, and keep the concise material alternatives considered, each with its rejection code and reason. REWRITE accepts no Operator candidate input.",
            "7. Linguistic uncertainty elevates the report; it does not block completion of the current REWRITE operation.",
            "8. Complete the rule-by-rule grammar assessment and concise translation-challenge report: list material urgency 2–4 items, consolidate repeated causes, and aggregate lower-level or automatically resolved matters.",
        ])
    elif workflow == "bic":
        lines.extend([
            "1. Review only the sealed predecessor rewrite candidate in this fresh task context.",
            "2. Read the routed predecessor material-challenge ledger and verify the completed REWRITE candidate independently. REWRITE has no Operator candidate-selection path.",
            "3. Do not read or reproduce first-pass rationale.",
            "4. Compare the candidate directly with SOURCE, verse by verse, for additions, omissions, semantic shifts, wrong senses, referent errors, grammar that obscures meaning, information-order errors, and altered or missing USFM content.",
            "5. Re-check every verb or construction choice behind a material challenge in the ledger, and resolve, revise, or carry it forward.",
            "6. Correct only supported fidelity, USFM, project-grammar, or governed candidate-decision issues, and return the complete corrected candidate.",
            "7. Complete the rule-by-rule grammar assessment for the final candidate.",
        ])
    elif operation == "rtc":
        lines.append(f"Composite RTC stage: `{rtc_stage}`.")
        if rtc_stage == "STRUCTURAL_ADJUDICATION":
            lines.extend([
                "1. Adjudicate only the supplied deterministic structural candidates.",
                "2. Do not perform the translation-and-meaning review in this stage.",
                "3. VRS mappings and coordinate differences are report-only structural evidence: they never block RTC or make a review portion indivisible. Ordinary mappings are not findings unless the bounded evidence proves a real structural difference.",
                "4. Do not request or use original-language Scripture in this stage.",
            ])
        elif rtc_stage == "REFERENCE_TEXT_COMPARISON":
            drift_enabled = str(
                dict((rtc_policy or {}).get("original_language") or {}).get(
                    "source_text_drift_adjudication", "PROHIBITED"
                )
            ).upper() == "ENABLED"
            if not drift_enabled:
                referral_instruction = (
                    "8. Source-text drift adjudication is PROHIBITED. Do not emit "
                    "ol_review_requests; assess only from the authorized non-OL evidence "
                    "routed to this stage."
                )
            elif is_ol_referral_contract(ol_referral_contract):
                referral_instruction = (
                    "8. Automatic WIP-Reference source adjudication is ENABLED under "
                    f"{ol_referral_contract}. Emit an ol_review_requests entry if and "
                    "only if every admission rule passes: (1) the difference changes the "
                    "core proposition; (2) WIP and REFERENCE communicate incompatible "
                    "meanings; (3) conflict_class is exactly one of "
                    "NEGATION_OR_POLARITY_CONFLICT, "
                    "PARTICIPANT_IDENTITY_OR_ROLE_CONFLICT, "
                    "CORE_EVENT_OR_STATE_CONFLICT, or "
                    "CORE_PROPOSITION_OMISSION_OR_ADDITION; (4) correctness genuinely "
                    "requires the applicable original-language text; (5) routed non-OL "
                    "evidence cannot settle the issue; (6) the request contains one issue "
                    "at the smallest necessary Scripture scope; and (7) the same normalized "
                    "conflict is not requested twice. Do not refer lexical nuance or "
                    "intensity, style, register, readability, grammar, spelling, punctuation, "
                    "USFM structure, ordinary consistency, equivalent paraphrase, or any "
                    "issue resolvable from routed non-OL evidence. Do not finalize the same "
                    "issue as an RTC finding. SAGE routes OT requests to the Job-bound Hebrew "
                    "resource and NT requests to the Job-bound Greek resource."
                )
            else:
                referral_instruction = (
                    f"8. Automatic WIP-Reference source adjudication is ENABLED. Defer every "
                    f"material content-bearing variance where choosing between "
                    f"{output_project_id} and {source_project_id} depends on the source text. "
                    "Emit one bounded ol_review_requests entry per variance and do not "
                    "finalize that same issue in this stage. SAGE routes OT requests to the "
                    "Job-bound Hebrew resource and NT requests to the Job-bound Greek "
                    "resource. Grammar, readability, punctuation, spelling, USFM/structure, "
                    "style, and ordinary consistency defects remain direct RTC findings and "
                    "must not be routed to OL."
                )
            lines.extend([
                *rtc_check_lines(rtc_policy, wip=output_project_id, ref=source_project_id),
                "3. Review every bounded primary coordinate in this work unit under every enabled check. SAGE has already formed and bounded this work unit deterministically. Do not re-plan, split, merge, or certify its mechanical boundaries.",
                f"4. Use {source_project_id} as the authorized Reference Project, the {output_project_id} grammar contract, local semantic evidence, any routed structural-stage result, and the explicitly labeled boundary context when present.",
                "5. Context-only coordinates may inform interpretation but must not appear in ordinary findings or OL requests.",
                "6. Treat each WIP or Reference verse bridge as one indivisible record while reviewing every coordinate it covers. Check bridge mapping under structure/completeness and check the complete bridged text against all corresponding WIP and Reference content under translation/meaning, whether their bridge shapes match or differ.",
                "7. Do not read original-language Scripture in this stage.",
                referral_instruction,
                "9. Review every WIP and Reference cross-reference span (`\\x ... \\x*`) under the sealed x-context policy. At minimum verify balanced containers and valid field structure. In NORMAL mode also compare presence, payload, and ordering; report missing, malformed, unexpected, or materially mismatched cross-references at the owning WIP coordinate. SAGE compares Scripture target numbers and footnote origin and text in code.",
                "10. SAGE already reports the routed preflight `direct_findings` (WIP/REFERENCE text gaps); do not restate them. For each preflight `marker_candidates` entry, decide whether the differing `\\add` or `\\nd` usage is material and report only material differences.",
                "11. Numbers: the preflight `numeric_candidates` compares WIP digits with the number index. Report no number finding for a `MATCH` verse; check `DIFFERS` and `NOT_IN_DIGITS` verses against the Reference. The NCA tool checks numbers in full.",
            ])
        else:
            lines.extend([
                "1. Automatically adjudicate exactly the material WIP-Reference variance requests inherited from the meaning stage.",
                f"2. Compare {output_project_id} and {source_project_id} with the testament-correct Job-bound Hebrew (OT) or Greek (NT) packet.",
                "3. Decide which rendering is closer to the routed source, whether both are defensible, or whether the evidence is inconclusive. Do not broaden this internal adjudication into the separate detailed Original-Language Review operation or into grammar, structure, style, consistency, or general RTC.",
                "4. Return exactly one structured ol_resolutions object per inherited request. A FINDING outcome must use that request's deferred_finding_id, cite actual routed OL evidence, and explain the source-text basis for the adjudication. List the original-language words the decision depends on in `ol_words`, with their lemma and parse; SAGE checks each against MACULA.",
                f"5. Set `decision` to exactly one of WIP_CLOSER_TO_SOURCE ({output_project_id} is closer to the source), REFERENCE_CLOSER_TO_SOURCE ({source_project_id} is closer), BOTH_DEFENSIBLE, or INCONCLUSIVE, consistent with `outcome`: FINDING goes with REFERENCE_CLOSER_TO_SOURCE (or INCONCLUSIVE), NO_FINDING with WIP_CLOSER_TO_SOURCE or BOTH_DEFENSIBLE, and INSUFFICIENT_EVIDENCE with INCONCLUSIVE. In `rationale`, name the Projects as {output_project_id} and {source_project_id}, not by role labels.",
            ])
    elif operation == "focused":
        lines.extend([
            *([f"Focus question: {focus}"] if focus else []),
            *([f"Check type: `{check_type}`."] if check_type else []),
            "1. Answer the one focus question only, using the routed evidence and check type.",
            "2. Do not broaden into Reference Text Comparison (RTC).",
            "3. Semantically review every assigned primary coordinate and structural candidate; SAGE owns mechanical coverage and receipts.",
        ])
    else:
        lines.extend([
            *([f"Focus question: {focus}"] if focus else []),
            f"1. Compare {output_project_id} directly with the relevant authoritative OL packet for the one question.",
            f"2. Use {source_project_id} as the authorized Reference Project.",
            "3. Do not broaden into commentary or a general book study.",
            "4. Semantically review every assigned primary coordinate and structural candidate; SAGE owns mechanical coverage and receipts.",
        ])
    return lines
