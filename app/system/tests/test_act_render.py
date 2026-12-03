"""act_render owns the Process brief: the only part of ACT.md a provider receives."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from sage.act_render import nca_phase_instruction, process_brief_lines, process_brief_section
from sage.llm_tasks import _act_control_capsule


def _stc_steps() -> list[str]:
    """Render the STC brief steps for a Greek primary authority."""
    return process_brief_lines(
        workflow="stc",
        operation="stc",
        rtc_stage=None,
        rtc_policy=None,
        ol_referral_contract=None,
        output_project_id="usWIP",
        source_project_id="GRK",
        ol_family="GRK",
    )


def test_stc_brief_names_the_ol_authority_and_never_a_reference_or_question() -> None:
    """STC compares WIP with the original language only; it has no Reference Project or focus question."""
    text = "\n".join(_stc_steps())
    assert "against the primary original-language authority `GRK` (`GRK`)" in text
    assert "Reference Project" not in text
    assert "one question" not in text


def test_stc_brief_steps_are_numbered_contiguously() -> None:
    """The maintenance rule in process_brief_lines: contiguous numbering within each branch."""
    numbers = [int(match.group(1)) for line in _stc_steps() if (match := re.match(r"(\d+)\. ", line))]
    assert numbers == list(range(1, len(numbers) + 1))
    assert len(numbers) == 15


def test_process_brief_section_keeps_structural_issues_inside_the_model_capsule() -> None:
    """Subsections use `###`, so the capsule (which stops at the next `## `) still carries them."""
    act = "\n".join([
        "# SAGE ACT Task: t",
        "",
        *process_brief_section(
            narrative_tag="en",
            steps=["1. Do the bounded review."],
            structural_issues=[{"reference": "MAT 1:2", "message": "absent in the source"}],
        ),
        "",
        "## Allowed model reads",
        "",
        "- `packets/wip.sfm` — `SUBJECT_TEXT`",
    ])
    capsule = _act_control_capsule(act)
    assert capsule.splitlines()[0] == "Canonical report narrative MUST use the Job-owned language tag `en`."
    assert "1. Do the bounded review." in capsule
    assert "### Structural issues" in capsule
    assert "- `MAT 1:2` — absent in the source" in capsule
    assert "Allowed model reads" not in capsule


def test_process_brief_section_omits_the_structural_subsection_when_there_are_no_issues() -> None:
    """No empty heading when the task has no structural issue."""
    lines = process_brief_section(narrative_tag="en", steps=["1. Step."])
    assert lines[0] == "## Process brief"
    assert not any(line.startswith("### ") for line in lines)


def test_parked_helper_briefs_carry_the_focus_question() -> None:
    """Targeted Check and OL Review briefs state the Operator's question (review finding RTC-3)."""
    common = dict(workflow="rtc", rtc_stage=None, rtc_policy=None, ol_referral_contract=None,
                  output_project_id="usWIP", source_project_id="usNIVv2")
    focused = process_brief_lines(operation="focused", focus="Who is speaking?", check_type="PARTICIPANT_REFERENCE", **common)
    assert focused[:2] == ["Focus question: Who is speaking?", "Check type: `PARTICIPANT_REFERENCE`."]
    ol_review = process_brief_lines(operation="ol", focus="Is the negation kept?", **common)
    assert ol_review[0] == "Focus question: Is the negation kept?"
    assert not any(line.startswith("Focus question") for line in process_brief_lines(operation="rtc", rtc_stage="STRUCTURAL_ADJUDICATION", **{k: v for k, v in common.items() if k != "rtc_stage"}))


def test_brief_names_context_only_coordinates() -> None:
    """The model is told which supplied verses are context only (review finding GP-4)."""
    section = process_brief_section(narrative_tag="en", steps=["1. Step."], context_references=["MAT 1:1", "MAT 1:3"])
    capsule = _act_control_capsule("\n".join(["# ACT", *section, "", "## Allowed writes"]))
    assert "report no finding or OL request on them): `MAT 1:1`, `MAT 1:3`." in capsule
    assert not any("Context-only" in line for line in process_brief_section(narrative_tag="en", steps=["1. Step."]))


def test_nca_instruction_is_rendered_here_and_unchanged() -> None:
    """NCA's model instruction lives in act_render (PO decision 2026-12-02) with its sealed wording.

    The pinned hash is the text sent before the move; changing the instruction changes NCA model
    behavior, so bump the NCA task version and re-qualify before updating this hash.
    """
    import hashlib

    from sage.numbers import model_tasks

    text = nca_phase_instruction("EXTRACTION")
    assert hashlib.sha256(text.encode("utf-8")).hexdigest() == (
        "0eb07162c358f249f62549bdf9968dac6d6641443aadc467660360123530fe04"
    )
    assert not hasattr(model_tasks, "_PHASE_INSTRUCTIONS")



_SKILLS_ROOT = Path(__file__).resolve().parents[1] / "skills"


@pytest.mark.parametrize(
    "skill",
    ["rtc", "rtc-focused-check", "rtc-original-language-review", "stc", "bic-inspect", "bic-rewrite", "bic-self-check"],
)
def test_skill_names_the_process_brief_as_what_the_model_receives(skill: str) -> None:
    """A Skill is controller-only: it names the Process brief as model input and never tells a model to read files."""
    text = " ".join((_SKILLS_ROOT / skill / "SKILL.md").read_text(encoding="utf-8").split())
    assert "Process brief from `ACT.md`" in text and "`act_render.py`" in text
    assert "are not sent to the model" in text
    for wording in ("Execute only the sealed", "Read every listed Skill reference", "Enforce the `LOCAL EVIDENCE BOUNDARY`"):
        assert wording not in text, (skill, wording)


def test_shared_skill_readme_says_the_references_are_only_hashed() -> None:
    """The shared references are hash-checked, never routed to a model."""
    text = " ".join((_SKILLS_ROOT / "global" / "README.md").read_text(encoding="utf-8").split())
    assert "validates and routes" not in text
    assert "the files are not sent to the model" in text


def test_nca_skill_names_its_capsule_as_what_the_model_receives() -> None:
    """NCA has no Process brief: its Skill names the phase instruction and the two pinned contracts (NCA-2)."""
    text = " ".join((_SKILLS_ROOT / "nca-numbers" / "SKILL.md").read_text(encoding="utf-8").split())
    assert "`nca_phase_instruction`" in text and "are not sent to the model" in text
    assert "`references/TARGET-EXTRACTION-CONTRACT.md`, then `references/COUNTING-CONVENTION.md`" in text
    assert "Execute only the" not in text


def _rtc_comparison_brief(checks: dict[str, bool] | None = None) -> list[str]:
    """Render the REFERENCE_TEXT_COMPARISON steps for one sealed check policy."""
    return process_brief_lines(
        workflow="rtc",
        operation="rtc",
        rtc_stage="REFERENCE_TEXT_COMPARISON",
        rtc_policy={"checks": checks} if checks is not None else None,
        ol_referral_contract=None,
        output_project_id="usWIP",
        source_project_id="usNIVv2",
    )


def test_rtc_brief_defines_every_category_of_every_enabled_check_on_its_own_line() -> None:
    """Review RTC-2 (PO 2026-12-03): the model gets one definition line per category, under its check."""
    from sage.rtc_policy import CATEGORY_CHECKS, DEFAULT_CHECKS

    lines = _rtc_comparison_brief()
    for check in DEFAULT_CHECKS:
        assert f"   `{check}`:" in lines
    for category in CATEGORY_CHECKS:
        assert sum(1 for line in lines if line.startswith(f"   - {category}: ")) == 1
    assert "   Not checked in this Run: none. Report nothing for the categories of a check that is not checked." in lines
    numbers = [int(match.group(1)) for line in lines if (match := re.match(r"(\d+)\. ", line))]
    assert numbers == list(range(1, len(numbers) + 1))


def test_rtc_brief_leaves_out_a_disabled_check_and_names_it() -> None:
    """A disabled check's categories are not defined, and the brief says the check is not run."""
    lines = _rtc_comparison_brief({"consistency": False, "language_readability": False})
    text = "\n".join(lines)
    assert "   - TERMINOLOGY:" not in text and "   - READABILITY:" not in text
    assert "   - QUOTATION:" in text and "   - PARTICIPANT_REFERENCE:" in text
    assert "Not checked in this Run: `language_readability`, `consistency`." in text


def test_rtc_category_map_follows_the_po_decision() -> None:
    """Quotation and participant reference belong to meaning; consistency keeps terminology only."""
    from sage.rtc_policy import CATEGORY_CHECKS

    assert CATEGORY_CHECKS["QUOTATION"] == "translation_meaning"
    assert CATEGORY_CHECKS["PARTICIPANT_REFERENCE"] == "translation_meaning"
    assert CATEGORY_CHECKS["READABILITY"] == "language_readability"
    assert [name for name, check in CATEGORY_CHECKS.items() if check == "consistency"] == ["TERMINOLOGY"]
    assert "OTHER" not in CATEGORY_CHECKS


def test_readability_is_a_schema_category_that_needs_no_grammar_rule() -> None:
    """READABILITY reports an awkward but grammatical sentence; only GRAMMAR must cite a rule."""
    from sage import act_outputs
    from sage.act_common import _required_review_checks

    assert "READABILITY" in act_outputs._ALLOWED_CATEGORIES
    required = _required_review_checks("rtc", None, "REFERENCE_TEXT_COMPARISON", {"checks": {"consistency": False}})
    assert "PARTICIPANT_REFERENCE" in required and "QUOTATION_STRUCTURE" in required
    assert "TERMINOLOGY" not in required
