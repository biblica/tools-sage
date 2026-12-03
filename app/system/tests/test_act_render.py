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
