"""Bounded storage, composite-RTC, project-grammar, and recovery invariants."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from .conftest import submit_with_receipt
from sage.exception_reports import exceptions_for_run
from sage.storage import storage_layout
from sage.act_outputs import (
    render_action_report,
    render_operator_note_text,
    validate_analysis_findings,
    validate_saw_findings,
)
from sage.act_tasks import (
    _review_portion_for_reference,
    aggregate_act_plan,
    create_act_task,
    submit_act_task,
)
from sage.bounded_target import merge_bounded_usfm, revert_target_scope
from sage.canon import PROJECT_ROLE_VALUES
from sage.errors import ConfigurationError, TransactionError, ValidationError
from sage.grammar import load_grammar_profile
from sage.hashing import sha256_file
from sage.plan_continuation import continue_saw_plan
from sage.registry import load_ecosystem
from sage.references import parse_scope
from sage.reset_state import reset_project_state
from sage.resource_mounts import set_resource_mount
from sage.rtc_planner import LEGACY_RTC_PLANNER_VERSION, RTC_PLANNER_VERSION
from sage.scripture import compile_project_scope
from sage.external_access import READ_WRITE_TARGET
from sage.jobs import JobStore
from sage.transactions import FileTransaction


def _initialize(package_root: Path, root: Path) -> None:
    """Initialize one disposable workspace through the public CLI."""
    env = dict(os.environ)
    env["PYTHONPATH"] = str(package_root / "system" / "src")
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    result = subprocess.run(
        [sys.executable, "-m", "sage.cli", "--settings", str(root / "ecosystem.yml"), "workspace", "initialize"],
        text=True,
        capture_output=True,
        env=env,
        check=False,
        timeout=40,
    )
    assert result.returncode == 0, result.stderr + result.stdout


@pytest.fixture
def long_citation_submission(tmp_path: Path):
    """Provide a complete RTC submission with a long, discontiguous Psalm citation."""
    refs = [f"PSA 119:{verse}" for verse in range(1, 177)]
    citation = "; ".join(refs[::2])
    document = {
        "schema_version": "2.0", "task_id": "rtc-long-citation",
        "operation": "rtc", "stage": "REFERENCE_TEXT_COMPARISON",
        "scope": "PSA 119:1-176", "focus": None, "check_type": None,
        "coverage": {"status": "COMPLETE", "reviewed_references": refs},
        "review_receipts": [{
            "receipt_id": "RR-PSA", "work_unit_id": "WU-PSA",
            "task_fingerprint": "citation-fixture", "reviewed_references": refs,
            "checks_performed": ["MEANING"],
            "evidence_summary": "Reviewed all assigned Psalm coordinates.",
        }],
        "findings": [{
            "finding_id": "F001", "target_reference": citation,
            "category": "MEANING", "issue": "A repeated expression needs review.",
            "required_action": "Review each cited occurrence.",
            "action_level": "REVIEW", "confidence": "HIGH",
            "evidence_ids": ["WIP", "REFERENCE"], "grammar_rule_ids": [],
            "original_language_evidence": "",
        }],
    }
    options = {
        "task_id": document["task_id"], "operation": "rtc", "workflow": "rtc",
        "scope_value": document["scope"], "focus": None, "check_type": None,
        "expected_references": refs, "structural_candidate_ids": [],
        "grammar_rule_ids": [], "allowed_evidence_ids": ["WIP", "REFERENCE"],
        "task_fingerprint": "citation-fixture", "required_review_checks": ["MEANING"],
        "expected_work_unit_ids": ["WU-PSA"],
    }

    def validate(**overrides):
        """Write the submitted evidence and invoke the current RTC validation boundary."""
        path = tmp_path / "long-citation.json"
        path.write_text(json.dumps(document), encoding="utf-8")
        return validate_analysis_findings(path, **{**options, **overrides})

    return document, citation, validate


def test_rtc_long_target_reference_survives_validation_and_reports(long_citation_submission) -> None:
    """Long in-scope citations survive admission and both human report formats intact."""
    document, citation, validate = long_citation_submission
    result = validate()
    assert result["findings"][0]["target_reference"] == citation
    assert citation in render_action_report(result)
    assert citation in render_operator_note_text(result)


def test_rtc_long_target_reference_survives_ol_request_and_resolution(long_citation_submission) -> None:
    """The complete citation survives both RTC referral and selective-OL validation."""
    document, citation, validate = long_citation_submission
    document["findings"] = []
    document["ol_review_requests"] = [_strict_referral(target_reference=citation)]
    meaning = validate(ol_referral_contract="RTC_OL_REFERRAL_ADMISSION_V1")
    request = meaning["ol_review_requests"][0]
    assert request["target_reference"] == citation
    document["stage"] = "SELECTIVE_OL_ADJUDICATION"
    document["ol_review_requests"] = []
    document["ol_resolutions"] = [{
        "request_id": request["request_id"], "target_reference": citation,
        "outcome": "NO_FINDING", "decision": "BOTH_DEFENSIBLE",
        "original_language_evidence": "The routed Hebrew evidence supports both readings.",
        "rationale": "The repeated expression introduces no discrepancy.",
    }]
    result = validate(
        rtc_stage="SELECTIVE_OL_ADJUDICATION",
        expected_ol_request_ids=[request["request_id"]], expected_ol_requests=[request],
    )
    assert result["ol_resolutions"][0]["target_reference"] == citation


def test_rtc_defective_findings_are_dropped_or_corrected_item_by_item(long_citation_submission) -> None:
    """One out-of-scope or uncited finding no longer rejects the unit; fixable fields are corrected."""
    document, _citation, validate = long_citation_submission
    good = dict(document["findings"][0])
    document["findings"] = [
        {**good, "finding_id": "F001", "action_level": "CHANGE", "confidence": "LOW", "required_action": ""},
        {**good, "finding_id": "F002", "target_reference": "PSA 120:1"},
        {**good, "finding_id": "F003", "category": "GRAMMAR", "grammar_rule_ids": ["NOT-A-RULE"]},
        {**good, "finding_id": "F004", "evidence_ids": ["WIP", "MADE-UP"]},
    ]
    result = validate(workflow="rtc")

    assert [row["finding_id"] for row in result["findings"]] == ["F001", "F004"]
    corrected = result["findings"][0]
    assert corrected["action_level"] == "REVIEW"
    assert corrected["required_action"]
    assert result["findings"][1]["evidence_ids"] == ["WIP"]
    codes = [(row["submitted_id"], row["code"], row["effect"]) for row in result["salvage_records"]]
    assert codes == [
        ("F001", "RTC_FINDING_CORRECTED", "CORRECTED"),
        ("F002", "RTC_FINDING_DROPPED", "FLAGGED"),
        ("F003", "RTC_FINDING_DROPPED", "FLAGGED"),
        ("F004", "RTC_FINDING_CORRECTED", "CORRECTED"),
    ]
    assert "A repeated expression" in result["salvage_records"][1]["message"]


def test_rtc_text_policy_filters_disabled_checks_and_immaterial_context_findings(long_citation_submission) -> None:
    """The sealed Text policy now has effect: disabled checks and immaterial \\nd findings are not reported."""
    document, _citation, validate = long_citation_submission
    good = dict(document["findings"][0])
    document["findings"] = [
        {**good, "finding_id": "F001", "category": "GRAMMAR", "grammar_rule_ids": []},
        {**good, "finding_id": "F002", "usfm_context": "nd", "material": False},
        {**good, "finding_id": "F003", "usfm_context": "nd", "material": True},
    ]
    policy = {
        "checks": {"language_readability": False},
        "usfm_contexts": {"add": "MATERIAL_ONLY", "nd": "MATERIAL_ONLY", "f": "STRUCTURE_ONLY", "x": "NORMAL"},
    }
    result = validate(workflow="rtc", rtc_policy=policy)

    assert [row["finding_id"] for row in result["findings"]] == ["F003"]
    assert result["findings"][0]["usfm_context"] == "nd" and result["findings"][0]["material"] is True
    reasons = [row["message"] for row in result["salvage_records"] if row["code"] == "RTC_FINDING_POLICY_FILTERED"]
    assert len(reasons) == 1 and "MATERIAL_ONLY" in reasons[0]
    assert any("language_readability" in row["message"] or "grammar" in row["message"] for row in result["salvage_records"])


def test_dedupe_drops_repeats_and_model_restatements_of_deterministic_findings() -> None:
    """Repeated findings and model STRUCTURE findings at a deterministic finding's verse are dropped."""
    from sage.findings import dedupe_findings

    base = {"target_reference": "MAT 1:2", "category": "MEANING", "issue": "Same  issue."}
    rows = [
        {**base, "finding_id": "A"},
        {**base, "finding_id": "B", "issue": "same issue."},
        {"finding_id": "C", "target_reference": "MAT 1:3", "category": "STRUCTURE", "issue": "Gap.", "detection": "DETERMINISTIC"},
        {"finding_id": "D", "target_reference": "MAT 1:3", "category": "STRUCTURE", "issue": "Missing text."},
    ]
    kept, dropped = dedupe_findings(rows)
    assert [row["finding_id"] for row in kept] == ["A", "C"]
    assert [row["finding_id"] for row in dropped] == ["B", "D"]


def test_ol_resolution_decision_contradicting_outcome_is_flagged(long_citation_submission) -> None:
    """A NO_FINDING outcome whose decision says REFERENCE is closer is kept but reported INCONCLUSIVE."""
    document, citation, validate = long_citation_submission
    document["findings"] = []
    document["ol_review_requests"] = [_strict_referral(target_reference=citation)]
    request = validate(ol_referral_contract="RTC_OL_REFERRAL_ADMISSION_V1")["ol_review_requests"][0]
    document["stage"] = "SELECTIVE_OL_ADJUDICATION"
    document["ol_review_requests"] = []
    document["ol_resolutions"] = [{
        "request_id": request["request_id"], "target_reference": citation,
        "outcome": "NO_FINDING", "decision": "REFERENCE_CLOSER_TO_SOURCE",
        "original_language_evidence": "The routed Hebrew evidence favours the Reference.",
        "rationale": "The Reference follows the Hebrew more closely.",
    }]
    result = validate(
        rtc_stage="SELECTIVE_OL_ADJUDICATION",
        expected_ol_request_ids=[request["request_id"]], expected_ol_requests=[request],
    )
    assert result["ol_resolutions"][0]["decision"] == "INCONCLUSIVE"
    [record] = result["salvage_records"]
    assert record["code"] == "RTC_OL_DECISION_OUTCOME_MISMATCH"
    assert record["effect"] == "CORRECTED"


@pytest.mark.parametrize("field", ["findings", "ol_review_requests", "ol_resolutions"])
def test_rtc_reference_text_budget_still_rejects_oversized_citations(long_citation_submission, field: str) -> None:
    """Reference fields retain the normal output-text budget instead of unlimited input."""
    document, _, validate = long_citation_submission
    oversized = "; ".join(["PSA 119:1"] * 1201)
    options = {}
    if field == "ol_review_requests":
        document["findings"] = []
        document[field] = [_strict_referral(target_reference=oversized)]
        # An unusable referral is dropped with a record; the unit is still accepted.
        result = validate(**options)
        assert result["ol_review_requests"] == []
        [record] = result["salvage_records"]
        assert record["code"] == "RTC_OL_REFERRAL_DROPPED"
        assert "exceeds 12000 characters" in record["message"]
        return
    elif field == "ol_resolutions":
        document["findings"] = []
        document["stage"] = "SELECTIVE_OL_ADJUDICATION"
        document[field] = [{"request_id": "OLR-1", "target_reference": oversized}]
        options = {"rtc_stage": document["stage"], "expected_ol_request_ids": ["OLR-1"]}
    else:
        document[field][0]["target_reference"] = oversized
        # An oversized finding citation drops that finding only; the unit is still accepted.
        result = validate(**options)
        assert result["findings"] == []
        assert "exceeds 12000 characters" in result["salvage_records"][0]["message"]
        return
    with pytest.raises(ValidationError, match="exceeds 12000 characters"):
        validate(**options)


@pytest.mark.parametrize("invalid_tail", ["PSA 120:1", "MAT 1:1", "PSA 119:?"])
def test_rtc_long_target_reference_retains_scope_and_syntax_checks(long_citation_submission, invalid_tail: str) -> None:
    """A valid long prefix cannot hide an unauthorized or malformed citation portion."""
    document, citation, validate = long_citation_submission
    document["findings"][0]["target_reference"] = citation + "; " + invalid_tail
    expected = "outside the bounded task scope" if invalid_tail != "PSA 119:?" else "Unknown Scripture book"
    result = validate()
    assert result["findings"] == []
    assert expected in result["salvage_records"][0]["message"]


def _plan_json(
    package_root: Path,
    root: Path,
    *,
    workflow: str,
    operation: str,
    scope: str,
) -> dict:
    """Build one public CLI preview and return its JSON document."""
    env = dict(os.environ)
    env["PYTHONPATH"] = str(package_root / "system" / "src")
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "sage.cli",
            "--settings",
            str(root / "ecosystem.yml"),
            "--json",
            "workflow",
            "plan",
            "--workflow",
            workflow,
            "--operation",
            operation,
            "--scope",
            scope,
        ],
        text=True,
        capture_output=True,
        env=env,
        check=False,
        timeout=40,
    )
    assert result.returncode == 0, result.stderr + result.stdout
    return json.loads(result.stdout)


def _write_two_chapter_mat_fixture(
    root: Path,
    *,
    chapter_one_max: int = 2,
) -> None:
    """Replace the one-chapter workspace text/VRS with two exact MAT chapters."""
    scripture = (
        "\\id MAT Fixture\n"
        "\\c 1\n"
        "\\s1 One cross-chapter section\n"
        "\\p\n"
        + "".join(
            f"\\v {verse} Chapter one, verse {verse}.\n"
            for verse in range(1, chapter_one_max + 1)
        )
        + "\\c 2\n"
        + "\\v 1 Chapter two, verse one.\n"
        + "\\v 2 Chapter two, verse two.\n"
    )
    for project in storage_layout(root).projects_root.iterdir():
        scripture_path = project / "41MAT.SFM"
        if scripture_path.is_file():
            scripture_path.write_text(scripture, encoding="utf-8")
    for name in ("eng.vrs", "org.vrs"):
        (root / "system" / "resources" / "scripture" / name).write_text(
            f"MAT 1:{chapter_one_max} 2:2\n",
            encoding="utf-8",
        )


def _write_bic_assessment(task: dict, output_path: Path) -> None:
    """Write governed grammar evidence required by BIC REWRITE/SELF-CHECK submission."""
    grammar = task["project_grammar"]
    (output_path.parent / "grammar-assessment.json").write_text(
        json.dumps({
            "schema_version": "1.0",
            "task_id": task["task_id"],
            "scope": task["scope"],
            "profile_id": grammar["profile_id"],
            "profile_sha256": grammar["profile_sha256"],
            "output_sha256": sha256_file(output_path),
            "rules": [
                {"rule_id": rule_id, "status": "PASS", "evidence": "Checked against the bounded candidate."}
                for rule_id in grammar["rule_ids"]
            ],
            "unresolved": [],
        }),
        encoding="utf-8",
    )
    if task["operation"] == "rewrite":
        (output_path.parent / "translation-challenges.json").write_text(
            json.dumps({
                "schema_version": "1.2",
                "task_id": task["task_id"],
                "operation": "rewrite",
                "scope": task["scope"],
                "output_sha256": sha256_file(output_path),
                "challenges": [],
            }),
            encoding="utf-8",
        )


def _submit_inspect(config, task: dict) -> None:
    """Submit one valid bounded INSPECT proposal."""
    manifest = Path(task["manifest_path"])
    payload = {
        "schema_version": "1.0",
        "operation_id": task["task_id"],
        "scope": task["scope"],
        "resource_fingerprints": task["resource_fingerprints"],
        "proposals": [{
            "submitted_id": "P1",
            "record_type": "LANGUAGE_RENDERING",
            "payload": {"source": "fixture", "target": "fixture"},
            "evidence_refs": [task["scope"]],
        }],
        "challenges": [],
    }
    (manifest.parent / "output" / "inspect-submission.json").write_text(json.dumps(payload), encoding="utf-8")
    submit_with_receipt(config, manifest)


def _meaning_document(manifest: dict, *, request_ref: str | None = None) -> dict:
    """Return one complete meaning-stage output with an optional OL deferral."""
    document = {
        "schema_version": "2.0",
        "narrative_language": manifest["narrative_language"],
        "task_id": manifest["task_id"],
        "operation": "rtc",
        "stage": "REFERENCE_TEXT_COMPARISON",
        "scope": manifest["scope"],
        "focus": None,
        "check_type": None,
        "coverage": {"status": "COMPLETE", "reviewed_references": list(manifest["expected_references"])},
        "structural_adjudications": [],
        "review_receipts": [{
            "receipt_id": "R-1",
            "work_unit_id": manifest["review_requirements"]["expected_work_unit_ids"][0],
            "task_fingerprint": manifest["task_fingerprint"],
            "reviewed_references": list(manifest["expected_references"]),
            "checks_performed": list(manifest["review_requirements"]["required_checks"]),
            "evidence_summary": "Reviewed the full bounded meaning scope against all routed evidence.",
        }],
        "findings": [],
    }
    if request_ref:
        document["ol_review_requests"] = [{
            "request_id": "OLR-1",
            "deferred_finding_id": "OL-F-001",
            "target_reference": request_ref,
            "question": "Resolve this exact bounded semantic ambiguity from the OL evidence.",
            "reason": "WIP and REFERENCE evidence do not resolve the issue.",
            "evidence_ids": [manifest["allowed_evidence_ids"][0]],
        }]
        if manifest.get("ol_referral_contract") == "SAW_OL_REFERRAL_ADMISSION_V1":
            document["ol_review_requests"][0].update(
                {
                    "conflict_class": "NEGATION_OR_POLARITY_CONFLICT",
                    "wip_proposition": "The subject did not leave.",
                    "reference_proposition": "The subject left.",
                    "fundamental_impact": "The core event polarity is reversed.",
                    "source_dependency": "UNRESOLVED_REQUIRES_ORIGINAL_LANGUAGE",
                }
            )
    return document


def _strict_meaning_manifest() -> dict:
    """Return a small sealed-contract fixture for direct output validation."""
    return {
        "task_id": "saw-rtc-jhn-v1",
        "scope": "JHN 1:1-2",
        "expected_references": ["JHN 1:1", "JHN 1:2"],
        "allowed_evidence_ids": ["WIP", "REFERENCE"],
        "task_fingerprint": "v1-fixture-fingerprint",
        "narrative_language": {
            "tag": "en",
            "authority": "CANONICAL_REPORT_NARRATIVE",
        },
        "review_requirements": {
            "expected_work_unit_ids": ["SAW-RTC-JHN-U001"],
            "required_checks": ["MEANING_EQUIVALENCE"],
        },
        "ol_referral_contract": "SAW_OL_REFERRAL_ADMISSION_V1",
    }


def _strict_referral(**overrides: object) -> dict:
    """Return one complete V1 referral, with literal independently checked values."""
    request = {
        "request_id": "OLR-1",
        "deferred_finding_id": "OL-F-001",
        "target_reference": "JHN 1:1",
        "question": "Which proposition is supported by the original-language text?",
        "reason": "The routed non-OL evidence cannot settle the fundamental conflict.",
        "evidence_ids": ["WIP", "REFERENCE"],
        "conflict_class": "NEGATION_OR_POLARITY_CONFLICT",
        "wip_proposition": "The subject did not leave.",
        "reference_proposition": "The subject left.",
        "fundamental_impact": "The core event polarity is reversed.",
        "source_dependency": "UNRESOLVED_REQUIRES_ORIGINAL_LANGUAGE",
    }
    request.update(overrides)
    return request


def _validate_strict_meaning(
    tmp_path: Path,
    requests: list[dict],
    *,
    findings: list[dict] | None = None,
    drift_policy: str | None = None,
) -> dict:
    """Validate one exact V1 fixture through the real SAW output boundary."""
    manifest = _strict_meaning_manifest()
    document = _meaning_document(manifest)
    document["ol_review_requests"] = requests
    document["findings"] = list(findings or [])
    output_path = tmp_path / "strict-findings.json"
    output_path.write_text(json.dumps(document), encoding="utf-8")
    return validate_saw_findings(
        output_path,
        task_id=manifest["task_id"],
        operation="rtc",
        rtc_stage="REFERENCE_TEXT_COMPARISON",
        scope_value=manifest["scope"],
        focus=None,
        check_type=None,
        expected_references=manifest["expected_references"],
        structural_candidate_ids=[],
        grammar_rule_ids=[],
        allowed_evidence_ids=manifest["allowed_evidence_ids"],
        task_fingerprint=manifest["task_fingerprint"],
        required_review_checks=manifest["review_requirements"]["required_checks"],
        expected_work_unit_ids=manifest["review_requirements"]["expected_work_unit_ids"],
        narrative_language="en",
        ol_referral_contract=manifest["ol_referral_contract"],
        source_text_drift_adjudication=drift_policy,
    )


def _validate_with_document(tmp_path: Path, document: dict) -> dict:
    """Validate one edited meaning-stage document against the strict fixture."""
    manifest = _strict_meaning_manifest()
    output_path = tmp_path / "partial-findings.json"
    output_path.write_text(json.dumps(document), encoding="utf-8")
    return validate_saw_findings(
        output_path,
        task_id=manifest["task_id"],
        operation="rtc",
        rtc_stage="REFERENCE_TEXT_COMPARISON",
        scope_value=manifest["scope"],
        focus=None,
        check_type=None,
        expected_references=manifest["expected_references"],
        structural_candidate_ids=[],
        grammar_rule_ids=[],
        allowed_evidence_ids=manifest["allowed_evidence_ids"],
        task_fingerprint=manifest["task_fingerprint"],
        required_review_checks=manifest["review_requirements"]["required_checks"],
        expected_work_unit_ids=manifest["review_requirements"]["expected_work_unit_ids"],
        narrative_language="en",
        ol_referral_contract=manifest["ol_referral_contract"],
    )


def test_partial_review_coverage_is_accepted_and_the_rest_is_not_assessed(tmp_path: Path) -> None:
    """A unit that reviewed only some coordinates keeps that work; the others are reported NOT_ASSESSED."""
    manifest = _strict_meaning_manifest()
    document = _meaning_document(manifest)
    document["coverage"] = {"status": "COMPLETE", "reviewed_references": ["JHN 1:1"]}
    document["review_receipts"][0]["reviewed_references"] = ["JHN 1:1"]

    result = _validate_with_document(tmp_path, document)

    assert result["coverage"]["status"] == "PARTIAL"
    assert result["coverage"]["reviewed_references"] == ["JHN 1:1"]
    assert result["coverage"]["not_assessed_references"] == ["JHN 1:2"]
    [record] = result["salvage_records"]
    assert record["code"] == "SAW_COVERAGE_PARTIAL"
    assert record["effect"] == "NOT_ASSESSED"
    assert record["coordinates"] == ["JHN 1:2"]


def test_claimed_coverage_without_receipt_evidence_is_not_assessed(tmp_path: Path) -> None:
    """Coordinate coverage alone is not review evidence: an unreceipted coordinate is not assessed."""
    manifest = _strict_meaning_manifest()
    document = _meaning_document(manifest)
    document["review_receipts"][0]["reviewed_references"] = ["JHN 1:2"]

    result = _validate_with_document(tmp_path, document)

    assert result["coverage"]["reviewed_references"] == ["JHN 1:2"]
    assert result["coverage"]["not_assessed_references"] == ["JHN 1:1"]


def test_review_with_no_receipted_coordinate_is_still_rejected(tmp_path: Path) -> None:
    """With nothing reviewed there is no work to keep, so the unit is resubmitted."""
    manifest = _strict_meaning_manifest()
    document = _meaning_document(manifest)
    document["coverage"] = {"status": "COMPLETE", "reviewed_references": ["JHN 1:1"]}
    document["review_receipts"][0]["reviewed_references"] = ["JHN 1:2"]

    with pytest.raises(ValidationError) as caught:
        _validate_with_document(tmp_path, document)

    assert caught.value.code == "RTC_REVIEW_EVIDENCE_INCOMPLETE"


def test_prohibited_drift_policy_drops_ol_requests_at_submit(tmp_path: Path) -> None:
    """Under the default PROHIBITED policy a request is dropped with a record, not left to stall Continue."""
    result = _validate_strict_meaning(tmp_path, [_strict_referral()], drift_policy="PROHIBITED")

    assert result["ol_review_requests"] == []
    [record] = result["salvage_records"]
    assert record["code"] == "SAW_OL_REQUEST_PROHIBITED"
    assert record["coordinate"] == "JHN 1:1"
    assert "Which proposition" in record["message"]
    enabled = _validate_strict_meaning(tmp_path, [_strict_referral()], drift_policy="ENABLED")
    assert len(enabled["ol_review_requests"]) == 1
    assert "salvage_records" not in enabled


@pytest.mark.parametrize(
    "conflict_class",
    (
        "NEGATION_OR_POLARITY_CONFLICT",
        "PARTICIPANT_IDENTITY_OR_ROLE_CONFLICT",
        "CORE_EVENT_OR_STATE_CONFLICT",
        "CORE_PROPOSITION_OMISSION_OR_ADDITION",
    ),
)
def test_strict_ol_referral_accepts_each_closed_conflict_class(
    tmp_path: Path,
    conflict_class: str,
) -> None:
    """Removing any approved class would incorrectly reject a qualified conflict."""
    result = _validate_strict_meaning(
        tmp_path,
        [_strict_referral(conflict_class=conflict_class)],
    )

    request = result["ol_review_requests"][0]
    assert request["conflict_class"] == conflict_class
    assert len(request["conflict_key"]) == 64


def test_strict_ol_referral_rejects_missing_admission_fields(tmp_path: Path) -> None:
    """A provider cannot bypass admission by omitting its structured assertions."""
    request = _strict_referral()
    del request["fundamental_impact"]

    result = _validate_strict_meaning(tmp_path, [request])

    assert result["ol_review_requests"] == []
    assert [row["code"] for row in result["salvage_records"]] == ["SAW_OL_REFERRAL_FIELDS_MISSING"]


def test_strict_ol_referral_rejects_unsupported_conflict_class(tmp_path: Path) -> None:
    """Lexical intensity cannot open the closed referral class vocabulary."""
    result = _validate_strict_meaning(
        tmp_path,
        [_strict_referral(conflict_class="LEXICAL_INTENSITY_DIFFERENCE")],
    )

    assert result["ol_review_requests"] == []
    assert [row["code"] for row in result["salvage_records"]] == ["SAW_OL_REFERRAL_CLASS_INVALID"]


def test_strict_ol_referral_rejects_equivalent_propositions(tmp_path: Path) -> None:
    """Equivalent propositions cannot be routed merely for different wording."""
    result = _validate_strict_meaning(
        tmp_path,
        [_strict_referral(reference_proposition=" the subject DID NOT leave. ")],
    )

    assert result["ol_review_requests"] == []
    assert [row["code"] for row in result["salvage_records"]] == ["SAW_OL_REFERRAL_ADMISSION_INVALID"]


def test_strict_ol_referral_rejects_duplicate_normalized_conflict(tmp_path: Path) -> None:
    """Changing provider IDs cannot create two tasks for one semantic conflict."""
    duplicate = _strict_referral(
        request_id="OLR-2",
        deferred_finding_id="OL-F-002",
        wip_proposition=" the SUBJECT did not leave. ",
        reference_proposition="THE SUBJECT LEFT.",
    )

    result = _validate_strict_meaning(tmp_path, [_strict_referral(), duplicate])

    assert [row["request_id"] for row in result["ol_review_requests"]] == ["OLR-1"]
    assert [row["code"] for row in result["salvage_records"]] == ["SAW_OL_REFERRAL_DUPLICATE"]


def test_strict_ol_referral_uses_specific_scope_error(tmp_path: Path) -> None:
    """An admitted source question remains bounded by its sealed meaning task."""
    result = _validate_strict_meaning(
        tmp_path,
        [_strict_referral(target_reference="JHN 1:3")],
    )

    assert result["ol_review_requests"] == []
    assert [row["code"] for row in result["salvage_records"]] == ["SAW_OL_REFERRAL_SCOPE_INVALID"]


def test_strict_ol_referral_uses_specific_evidence_error(tmp_path: Path) -> None:
    """Admission cannot cite evidence that the controller did not route."""
    result = _validate_strict_meaning(
        tmp_path,
        [_strict_referral(evidence_ids=["EXTERNAL_COMMENTARY"])],
    )

    assert result["ol_review_requests"] == []
    assert [row["code"] for row in result["salvage_records"]] == ["SAW_OL_REFERRAL_EVIDENCE_INVALID"]


def test_strict_ol_referral_rejects_final_finding_overlap(tmp_path: Path) -> None:
    """The same issue cannot be both final and deferred to source adjudication."""
    finding = {
        "finding_id": "OL-F-001",
        "target_reference": "JHN 1:1",
        "category": "MEANING",
        "issue": "The two renderings assert opposite event polarity.",
        "required_action": "Resolve the issue after source adjudication.",
        "action_level": "REVIEW",
        "confidence": "HIGH",
        "evidence_ids": ["WIP", "REFERENCE"],
        "grammar_rule_ids": [],
        "original_language_evidence": "",
    }

    result = _validate_strict_meaning(tmp_path, [_strict_referral()], findings=[finding])

    assert [row["finding_id"] for row in result["findings"]] == ["OL-F-001"]
    assert result["ol_review_requests"] == []
    assert [row["code"] for row in result["salvage_records"]] == ["SAW_OL_REFERRAL_FINDING_OVERLAP"]


def test_legacy_meaning_output_without_contract_retains_sealed_schema(tmp_path: Path) -> None:
    """Absence of V1 keeps an already-sealed task on its original referral contract."""
    manifest = _strict_meaning_manifest()
    manifest.pop("ol_referral_contract")
    document = _meaning_document(manifest, request_ref="JHN 1:1")
    output_path = tmp_path / "legacy-findings.json"
    output_path.write_text(json.dumps(document), encoding="utf-8")

    result = validate_saw_findings(
        output_path,
        task_id=manifest["task_id"],
        operation="rtc",
        rtc_stage="REFERENCE_TEXT_COMPARISON",
        scope_value=manifest["scope"],
        focus=None,
        check_type=None,
        expected_references=manifest["expected_references"],
        structural_candidate_ids=[],
        grammar_rule_ids=[],
        allowed_evidence_ids=manifest["allowed_evidence_ids"],
        task_fingerprint=manifest["task_fingerprint"],
        required_review_checks=manifest["review_requirements"]["required_checks"],
        expected_work_unit_ids=manifest["review_requirements"]["expected_work_unit_ids"],
        narrative_language="en",
    )

    assert "conflict_key" not in result["ol_review_requests"][0]


def test_bounded_target_merge_preserves_out_of_scope_content() -> None:
    """Replace only governed verses while retaining all neighbouring TARGET content."""
    target = "\\id MAT Target\n\\c 1\n\\p\n\\v 1 OLD ONE\n\\v 2 KEEP TWO\n\\v 3 KEEP THREE\n"
    candidate = "\\id MAT Candidate\n\\c 1\n\\p\n\\v 1 NEW ONE\n"
    merged = merge_bounded_usfm(target, candidate, "MAT 1:1")
    assert "\\v 1 NEW ONE" in merged
    assert "\\v 2 KEEP TWO" in merged
    assert "\\v 3 KEEP THREE" in merged
    assert "OLD ONE" not in merged


def test_mapped_target_commit_preserves_existing_filename_and_reverts_scope(package_root: Path, make_workspace, tmp_path: Path) -> None:
    """Commit and revert one bounded scope in the existing mapped Paratext book without duplication."""
    root = make_workspace(qualification_status="VALIDATED")
    external = tmp_path / "PTTarget"
    external.mkdir()
    target = external / "41MAT.SFM"
    target.write_text("\\id MAT Existing\n\\c 1\n\\p\n\\v 1 OLD ONE\n\\v 2 KEEP TWO\n", encoding="utf-8")
    set_resource_mount(root, project_id="usBOLx1", external_path=external, access_mode=READ_WRITE_TARGET)
    _initialize(package_root, root)
    config = load_ecosystem(root / "ecosystem.yml")

    inspect = create_act_task(config, workflow="bic", operation="inspect", output_project_id="usBOLx1", contemporary_source_id="idKKHv0", scope_value="MAT 1:1")
    _submit_inspect(config, inspect)
    rewrite = create_act_task(config, workflow="bic", operation="rewrite", output_project_id="usBOLx1", contemporary_source_id="idKKHv0", scope_value="MAT 1:1")
    rewrite_manifest = Path(rewrite["manifest_path"])
    rewrite_output = rewrite_manifest.parent / "output" / "rewrite.usfm"
    rewrite_output.write_text("\\id MAT Candidate\n\\c 1\n\\p\n\\v 1 NEW ONE\n", encoding="utf-8")
    _write_bic_assessment(rewrite, rewrite_output)
    submit_with_receipt(config, rewrite_manifest)
    check = create_act_task(config, workflow="bic", operation="self_check", output_project_id="usBOLx1", contemporary_source_id="idKKHv0", scope_value="MAT 1:1", predecessor_task=str(rewrite_manifest))
    check_manifest = Path(check["manifest_path"])
    check_output = check_manifest.parent / "output" / "self-check.usfm"
    check_output.write_text("\\id MAT Candidate\n\\c 1\n\\p\n\\v 1 NEW ONE\n", encoding="utf-8")
    _write_bic_assessment(check, check_output)
    result = submit_with_receipt(config, check_manifest)

    assert Path(result["commit"]["target_file"]) == target.resolve()
    assert sorted(path.name for path in external.glob("*.SFM")) == ["41MAT.SFM"]
    assert "\\v 1 NEW ONE" in target.read_text(encoding="utf-8")
    assert "\\v 2 KEEP TWO" in target.read_text(encoding="utf-8")

    store = JobStore(config.root, config.settings_path)
    project = store.load_job(check["job_id"], tool="bic")
    reverted = revert_target_scope(
        job_root=project.root,
        target_file=target,
        scope_value="MAT 1:1",
        transaction_root=config.workflow("bic").transaction_root,
        allowed_roots=(external,),
    )
    assert reverted["scope"] == "MAT 1:1"
    restored = target.read_text(encoding="utf-8")
    assert "\\v 1 OLD ONE" in restored
    assert "\\v 2 KEEP TWO" in restored


def test_transaction_refuses_target_changed_after_staging(tmp_path: Path) -> None:
    """Never overwrite a target whose bytes changed after transaction staging."""
    target = tmp_path / "41MAT.SFM"
    target.write_text("before", encoding="utf-8")
    tx = FileTransaction(tmp_path / "tx", "TEST", allowed_roots=(tmp_path,))
    tx.stage_text(target, "after")
    target.write_text("operator change", encoding="utf-8")
    with pytest.raises(TransactionError, match="changed after staging"):
        tx.commit()
    assert target.read_text(encoding="utf-8") == "operator change"


def test_invalid_job_binding_leaves_no_persisted_job(make_workspace) -> None:
    """Resolve semantic resource bindings before creating Job state on disk."""
    root = make_workspace(qualification_status="VALIDATED")
    config = load_ecosystem(root / "ecosystem.yml")
    store = JobStore(config.root, config.settings_path)
    project_id = "BIC_idKKHv0-usNIVv2-DOES_NOT_EXIST"
    with pytest.raises((ConfigurationError, ValidationError)):
        store.create_job(
            tool="bic",
            job_id=project_id,
            display_name="Invalid",
            bindings={
                "content_source": "idKKHv0",
                "lexical_donor": "usNIVv2",
                "generated_target": "DOES_NOT_EXIST",
                "original_language_greek": "GRK",
                "original_language_hebrew": "HEB",
            },
        )
    assert not (storage_layout(root).jobs_root / "bic" / project_id).exists()


def test_same_project_saw_bindings_leave_no_persisted_job(make_workspace) -> None:
    """Reject a SAW Job whose WIP and REFERENCE cannot have distinct runtime semantics."""
    root = make_workspace(qualification_status="VALIDATED")
    store = JobStore(root, root / "ecosystem.yml")
    job_id = "SAW_usNIRVv2-usNIRVv2"

    with pytest.raises(ValidationError) as raised:
        store.create_job(
            tool="saw",
            job_id=job_id,
            display_name="Invalid self-comparison",
            bindings={
                "wip": "usNIRVv2",
                "reference": "usNIRVv2",
                "original_language_greek": "GRK",
                "original_language_hebrew": "HEB",
            },
        )

    assert raised.value.code == "PROJECT_BINDING_ROLE_CONFLICT"
    assert raised.value.details == {
        "project_id": "usNIRVv2",
        "conflicting_roles": ["WIP", "REFERENCE"],
    }
    assert "different SAGE Projects" in (raised.value.next_action or "")
    assert not (storage_layout(root).jobs_root / "saw" / job_id).exists()


def test_existing_same_project_saw_job_is_reported_before_runtime_generation(make_workspace) -> None:
    """Classify a legacy self-comparison Job as actionable without writing derived runtime files."""
    root = make_workspace(qualification_status="VALIDATED")
    store = JobStore(root, root / "ecosystem.yml")
    default = next(job for job in store.bootstrap_default_jobs() if job.tool == "saw")
    raw = yaml.safe_load(default.manifest_path.read_text(encoding="utf-8"))
    job_id = "SAW_usNIRVv2-usNIRVv2"
    raw["job_id"] = job_id
    raw["display_name"] = "Invalid self-comparison"
    raw["bindings"]["wip"] = "usNIRVv2"
    raw["bindings"]["reference"] = "usNIRVv2"
    manifest = store.job_root("saw", job_id) / "job.yml"
    manifest.parent.mkdir(parents=True)
    manifest.write_text(
        yaml.safe_dump(raw, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )

    report = store.discover_report("saw", include_archived=True)

    issue = next(item for item in report.issues if item.job_id == job_id)
    assert issue.code == "PROJECT_BINDING_ROLE_CONFLICT"
    assert issue.details == {
        "project_id": "usNIRVv2",
        "conflicting_roles": ["WIP", "REFERENCE"],
    }
    assert "different SAGE Projects" in (issue.next_action or "")
    assert not (store.controller_jobs_root / "saw" / job_id / "runtime.yml").exists()
    with pytest.raises(ConfigurationError) as raised:
        store.load_job(job_id, tool="saw")
    assert raised.value.code == "PROJECT_BINDING_ROLE_CONFLICT"



def test_job_load_rejects_semantically_tampered_binding(make_workspace) -> None:
    """Reject a persisted Job whose resource binding no longer satisfies its declared role."""
    root = make_workspace(qualification_status="VALIDATED")
    config = load_ecosystem(root / "ecosystem.yml")
    store = JobStore(config.root, config.settings_path)
    project = store.create_job(
        tool="bic",
        job_id="BIC_idKKHv0-usNIVv2-usBOLx1",
        display_name="Tamper test",
        bindings={
            "content_source": "idKKHv0",
            "lexical_donor": "usNIVv2",
            "generated_target": "usBOLx1",
            "original_language_greek": "GRK",
            "original_language_hebrew": "HEB",
        },
    )
    raw = yaml.safe_load(project.manifest_path.read_text(encoding="utf-8"))
    raw["bindings"]["generated_target"] = "usWIP"
    project.manifest_path.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")
    with pytest.raises(ConfigurationError, match="canonical identity does not match bindings"):
        store.load_job(project.job_id, tool="bic")


def test_job_discovery_reports_all_missing_saw_projects_and_keeps_valid_jobs(make_workspace) -> None:
    """One stale SAW manifest must not hide valid Jobs or stop after its first missing binding."""
    root = make_workspace(qualification_status="VALIDATED")
    store = JobStore(root, root / "ecosystem.yml")
    projects = store.bootstrap_default_jobs()
    stale = next(project for project in projects if project.tool == "saw")
    valid = store.create_job(
        tool="saw",
        job_id="SAW_usBOLx1-usNIRVv2",
        display_name="Valid comparison",
        bindings={
            "wip": "usBOLx1",
            "reference": "usNIRVv2",
            "original_language_greek": "GRK",
            "original_language_hebrew": "HEB",
        },
    )
    raw = yaml.safe_load((root / "ecosystem.yml").read_text(encoding="utf-8"))
    del raw["projects"]["usWIP"]
    del raw["projects"]["usNIVv2"]
    (root / "ecosystem.yml").write_text(
        yaml.safe_dump(raw, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )

    report = store.discover_report("saw", include_archived=True)

    assert [job.job_id for job in report.jobs] == [valid.job_id]
    assert len(report.issues) == 1
    issue = report.issues[0]
    assert issue.job_id == stale.job_id
    assert issue.code == "PROJECT_BINDING_MISMATCH"
    assert issue.details["missing_project_bindings"] == [
        {"binding": "wip", "role": "WIP", "project_id": "usWIP"},
        {"binding": "reference", "role": "REFERENCE", "project_id": "usNIVv2"},
    ]
    assert "Add Projects to SAGE" in (issue.next_action or "")

    with pytest.raises(ConfigurationError) as raised:
        store.load_job(stale.job_id, tool="saw")
    assert raised.value.code == "PROJECT_BINDING_MISMATCH"
    assert raised.value.details == issue.details


def test_job_discovery_uses_same_missing_project_report_for_bic(make_workspace) -> None:
    """BIC SOURCE, DONOR, and TARGET bindings use the same Project-Inventory guard."""
    root = make_workspace(qualification_status="VALIDATED")
    store = JobStore(root, root / "ecosystem.yml")
    projects = store.bootstrap_default_jobs()
    stale = next(project for project in projects if project.tool == "bic")
    raw = yaml.safe_load((root / "ecosystem.yml").read_text(encoding="utf-8"))
    for project_id in ("idKKHv0", "usNIVv2", "usBOLx1"):
        del raw["projects"][project_id]
    (root / "ecosystem.yml").write_text(
        yaml.safe_dump(raw, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )

    report = store.discover_report("bic", include_archived=True)

    assert not report.jobs
    assert len(report.issues) == 1
    assert report.issues[0].job_id == stale.job_id
    assert report.issues[0].details["missing_project_bindings"] == [
        {"binding": "content_source", "role": "SOURCE", "project_id": "idKKHv0"},
        {"binding": "lexical_donor", "role": "DONOR", "project_id": "usNIVv2"},
        {"binding": "generated_target", "role": "TARGET", "project_id": "usBOLx1"},
    ]


def test_direct_bic_chain_reuses_same_run(package_root: Path, make_workspace) -> None:
    """Direct BIC stages for the same project/scope continue one governed Run."""
    root = make_workspace(qualification_status="VALIDATED")
    _initialize(package_root, root)
    config = load_ecosystem(root / "ecosystem.yml")
    inspect = create_act_task(config, workflow="bic", operation="inspect", output_project_id="usBOLx1", contemporary_source_id="idKKHv0", scope_value="MAT 1:1")
    _submit_inspect(config, inspect)
    rewrite = create_act_task(config, workflow="bic", operation="rewrite", output_project_id="usBOLx1", contemporary_source_id="idKKHv0", scope_value="MAT 1:1")
    assert inspect["job_id"] == rewrite["job_id"]
    assert inspect["run_id"] == rewrite["run_id"]
    manifest = json.loads(Path(rewrite["manifest_path"]).read_text(encoding="utf-8"))
    assert manifest["schema_version"] == "2.4"
    assert manifest["narrative_language"] == {
        "tag": "en",
        "authority": "CANONICAL_REPORT_NARRATIVE",
    }
    assert manifest["resource_bindings"] == {
        "SOURCE": "idKKHv0",
        "DONOR": "usNIVv2",
        "TARGET": "usBOLx1",
        "ORIGINAL_LANGUAGE_GREEK": "GRK",
        "ORIGINAL_LANGUAGE_HEBREW": "HEB",
    }


def test_restart_and_reset_state_do_not_modify_target_scripture(package_root: Path, make_workspace) -> None:
    """Analytical restart and runtime reset preserve committed TARGET Scripture bytes."""
    root = make_workspace(qualification_status="VALIDATED")
    _initialize(package_root, root)
    config = load_ecosystem(root / "ecosystem.yml")
    task = create_act_task(config, workflow="bic", operation="inspect", output_project_id="usBOLx1", contemporary_source_id="idKKHv0", scope_value="MAT 1:1")
    target = config.project("usBOLx1").path / "41MAT.SFM"
    before = sha256_file(target)
    store = JobStore(config.root, config.settings_path)
    project = store.load_job(task["job_id"], tool="bic")
    restarted = store.restart_bic_scope(project, scope="MAT 1:1")
    assert restarted.run_id != task["run_id"]
    assert sha256_file(target) == before
    reset_project_state(config)
    assert sha256_file(target) == before


def test_saw_submission_canonicalizes_provider_local_finding_id_syntax(package_root: Path, make_workspace) -> None:
    """Provider punctuation in a local finding handle must not abort a completed SAW unit."""
    root = make_workspace(qualification_status="VALIDATED", verse_max=3)
    _initialize(package_root, root)
    config = load_ecosystem(root / "ecosystem.yml")
    plan = create_act_task(
        config, workflow="saw", operation="rtc", output_project_id="usWIP",
        contemporary_source_id="usNIVv2", scope_value="MAT 1:1-3"
    )
    manifest_path = Path(plan["manifest_path"])
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    document = _meaning_document(manifest)
    submitted_id = "MAT 1:1 finding #1"
    document["findings"] = [{
        "finding_id": submitted_id,
        "target_reference": "MAT 1:1",
        "category": "MEANING",
        "issue": "Fixture discrepancy.",
        "required_action": "Review the bounded wording.",
        "action_level": "REVIEW",
        "confidence": "MEDIUM",
        "evidence_ids": [manifest["allowed_evidence_ids"][0]],
        "grammar_rule_ids": [],
        "original_language_evidence": "",
    }]
    output_path = manifest_path.parent / "output" / "findings.json"
    output_path.write_text(json.dumps(document), encoding="utf-8")

    result = submit_with_receipt(config, manifest_path)

    assert result["status"] == "FINALIZED"
    normalized = json.loads(
        (manifest_path.parent / "validation" / "normalized-findings.json").read_text(encoding="utf-8")
    )
    finding_id = normalized["findings"][0]["finding_id"]
    assert finding_id != submitted_id.upper()
    assert finding_id.startswith("MAT-1-1-FINDING-1-")
    assert len(finding_id) <= 64


def test_rtc_task_reports_empty_reference_coordinate_without_aborting(
    package_root: Path,
    make_workspace,
) -> None:
    """A one-verse WIP scope survives when the ready REFERENCE has no such verse."""
    root = make_workspace(qualification_status="VALIDATED", verse_max=2)
    reference_file = root.parent / "localdata/work/projects/usNIVv2/41MAT.SFM"
    reference_file.write_text(
        "\n".join(
            line for line in reference_file.read_text(encoding="utf-8").splitlines()
            if not line.startswith("\\v 2 ")
        ) + "\n",
        encoding="utf-8",
    )
    _initialize(package_root, root)

    plan = create_act_task(
        load_ecosystem(root / "ecosystem.yml"),
        workflow="saw",
        operation="rtc",
        output_project_id="usWIP",
        contemporary_source_id="usNIVv2",
        scope_value="MAT 1:2",
    )

    manifest_path = Path(plan["manifest_path"])
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["expected_references"] == ["MAT 1:2"]
    assert manifest["packets"]["contemporary_source"]["atomic_references"] == []
    assert len(manifest["source_text_issues"]) == 1
    issue = manifest["source_text_issues"][0]
    assert issue["status"] == "REPORT_ONLY"
    assert issue["classification"] == "STRUCTURE_PROBLEM"
    assert issue["structure_status"] == "VERSIFICATION_MISMATCH"
    assert issue["text_relation"] == "ADDITION"
    # The structural issue and its rule are inside the capsule, the only ACT text the model gets (GP-4).
    from sage.llm_tasks import _act_control_capsule

    capsule = _act_control_capsule((manifest_path.parent / "ACT.md").read_text(encoding="utf-8"))
    assert "### Structural issues" in capsule
    assert "Do not invent wording for source coordinates reported as absent" in capsule
    assert "- `MAT 1:2` — " in capsule
    assert issue["workflow"] == "RTC"
    assert issue["source_project_id"] == "usNIVv2"
    assert issue["wip_project_id"] == "usWIP"
    assert issue["reference"] == "MAT 1:2"
    assert "Do not invent wording for source coordinates reported as absent" in Path(
        plan["act_path"]
    ).read_text(encoding="utf-8")

    config = load_ecosystem(root / "ecosystem.yml")
    output_path = manifest_path.parent / "output/findings.json"
    output_path.write_text(json.dumps(_meaning_document(manifest)), encoding="utf-8")
    # RTC output without a provider receipt is an integrity failure, not an UNRECORDED route.
    with pytest.raises(ValidationError) as missing_receipt:
        submit_act_task(config, manifest_path)
    assert missing_receipt.value.code == "EXECUTION_RECEIPT_MISSING"
    submit_with_receipt(config, manifest_path)
    final = continue_saw_plan(config, Path(plan["plan_path"]))
    aggregate = json.loads(Path(final["aggregate_path"]).read_text(encoding="utf-8"))
    assert aggregate["source_comparison_status"] == "COMPLETE_WITH_STRUCTURE_PROBLEMS"
    assert aggregate["source_text_issues"] == manifest["source_text_issues"]
    report = Path(final["report_path"]).read_text(encoding="utf-8")
    assert "## Structural issues" in report
    assert "MAT 1:2" in report


def test_selective_ol_stage_is_exactly_scoped_and_requires_ol_evidence(package_root: Path, make_workspace) -> None:
    """Selective OL reviews only requested coordinates and cannot submit a finding without OL evidence."""
    # Maintenance invariant: the admitted MAT 1:2 question must be the only source
    # scope inherited by the adjudication task and its final aggregate.
    root = make_workspace(qualification_status="VALIDATED", verse_max=3)
    _initialize(package_root, root)
    saw_profile = root / "system" / "config" / "workflows" / "saw" / "profile.yml"
    saw_raw = yaml.safe_load(saw_profile.read_text(encoding="utf-8"))
    saw_raw["check_policy"]["rtc"]["original_language"]["source_text_drift_adjudication"] = "ENABLED"
    saw_profile.write_text(yaml.safe_dump(saw_raw, sort_keys=False), encoding="utf-8")
    config = load_ecosystem(root / "ecosystem.yml")
    plan = create_act_task(config, workflow="saw", operation="rtc", output_project_id="usWIP", contemporary_source_id="usNIVv2", scope_value="MAT 1:1-3")
    assert plan["current_stage"] == "REFERENCE_TEXT_COMPARISON"
    assert plan["ol_referral_contract"] == "SAW_OL_REFERRAL_ADMISSION_V1"
    meaning_path = Path(plan["manifest_path"])
    meaning = json.loads(meaning_path.read_text(encoding="utf-8"))
    assert meaning["ol_referral_contract"] == "SAW_OL_REFERRAL_ADMISSION_V1"
    act_text = (meaning_path.parent / "ACT.md").read_text(encoding="utf-8")
    assert "if and only if every admission rule passes" in act_text
    assert "PARTICIPANT_IDENTITY_OR_ROLE_CONFLICT" in act_text
    assert "lexical nuance or intensity" in act_text
    assert "equivalent paraphrase" in act_text
    assert "OT requests to the Job-bound Hebrew resource and NT requests to the Job-bound Greek resource" in act_text
    assert "one issue at the smallest necessary Scripture scope" in act_text
    (meaning_path.parent / "output" / "findings.json").write_text(json.dumps(_meaning_document(meaning, request_ref="MAT 1:2")), encoding="utf-8")
    submit_with_receipt(config, meaning_path)
    next_stage = continue_saw_plan(config, Path(plan["plan_path"]))
    ol_path = Path(next_stage["next_unit"]["manifest_path"])
    assert next_stage["next_unit"]["review_portion_index"] == 1
    assert next_stage["next_unit"]["review_portion_total"] == 1
    assert next_stage["next_unit"]["stage_case_index"] == 1
    assert next_stage["next_unit"]["stage_case_total"] == 1
    ol = json.loads(ol_path.read_text(encoding="utf-8"))
    request = ol["review_requirements"]["expected_ol_requests"][0]
    request_id = request["request_id"]
    deferred_finding_id = request["deferred_finding_id"]
    assert ol["expected_references"] == ["MAT 1:2"]
    assert ol["review_requirements"]["expected_ol_request_ids"] == [request_id]
    assert request["submitted_request_id"] == "OLR-1"
    assert request["submitted_deferred_finding_id"] == "OL-F-001"
    assert request["conflict_class"] == "NEGATION_OR_POLARITY_CONFLICT"
    assert len(request["conflict_key"]) == 64
    assert ol["ol_referral_contract"] == "SAW_OL_REFERRAL_ADMISSION_V1"
    assert ol["review_portion_index"] == 1
    assert ol["review_portion_total"] == 1
    assert ol["stage_case_index"] == 1
    assert ol["stage_case_total"] == 1
    assert ol["packets"]["original_language"]["evidence_id"] == "ORIGINAL_LANGUAGE_GREEK"
    assert "ORIGINAL_LANGUAGE_GREEK" in ol["allowed_evidence_ids"]
    assert "ORIGINAL_LANGUAGE" not in ol["allowed_evidence_ids"]
    assert not any("rtc-predecessor" in str(row["path"]) for row in ol["allowed_reads"])
    assert any("rtc-predecessor" in str(row["path"]) for row in ol["governance_inputs"])

    bad = {
        "schema_version": "2.0",
        "narrative_language": ol["narrative_language"],
        "task_id": ol["task_id"],
        "operation": "rtc",
        "stage": "SELECTIVE_OL_ADJUDICATION",
        "scope": ol["scope"],
        "focus": None,
        "check_type": None,
        "coverage": {"status": "COMPLETE", "reviewed_references": ["MAT 1:2"]},
        "review_receipts": [{
            "receipt_id": "R-OL",
            "work_unit_id": ol["review_requirements"]["expected_work_unit_ids"][0],
            "task_fingerprint": ol["task_fingerprint"],
            "reviewed_references": ["MAT 1:2"],
            "checks_performed": list(ol["review_requirements"]["required_checks"]),
            "evidence_summary": "Reviewed the exact inherited OL request.",
        }],
        "structural_adjudications": [],
        "ol_resolutions": [{
            "request_id": request_id,
            "target_reference": "MAT 1:2",
            "outcome": "FINDING",
            "finding_id": deferred_finding_id,
            "original_language_evidence": "",
            "rationale": "Claims a finding without evidence.",
        }],
        "findings": [{
            "finding_id": deferred_finding_id,
            "target_reference": "MAT 1:2",
            "category": "MEANING",
            "issue": "Fixture issue.",
            "required_action": "Review.",
            "action_level": "REVIEW",
            "confidence": "MEDIUM",
            "evidence_ids": [ol["allowed_evidence_ids"][0]],
            "grammar_rule_ids": [],
            "original_language_evidence": "",
        }],
    }
    bad_path = ol_path.parent / "output" / "bad-findings.json"
    bad_path.write_text(json.dumps(bad), encoding="utf-8")
    with pytest.raises(ValidationError, match="original_language_evidence"):
        validate_saw_findings(
            bad_path,
            task_id=ol["task_id"],
            operation="rtc",
            rtc_stage="SELECTIVE_OL_ADJUDICATION",
            scope_value=ol["scope"],
            focus=None,
            check_type=None,
            expected_references=ol["expected_references"],
            structural_candidate_ids=ol["review_requirements"].get("structural_candidate_ids", []),
            grammar_rule_ids=ol["project_grammar"]["rule_ids"],
            allowed_evidence_ids=ol["allowed_evidence_ids"],
            expected_work_unit_ids=ol["review_requirements"]["expected_work_unit_ids"],
            task_fingerprint=ol["task_fingerprint"],
            required_review_checks=ol["review_requirements"]["required_checks"],
            expected_ol_request_ids=ol["review_requirements"]["expected_ol_request_ids"],
            expected_ol_requests=ol["review_requirements"]["expected_ol_requests"],
        )

    bad_path.unlink()
    good = dict(bad)
    good["ol_resolutions"] = [{
        "request_id": request_id,
        "target_reference": "MAT 1:2",
        "outcome": "NO_FINDING",
        "original_language_evidence": "The routed Greek evidence resolves the inherited question without supporting a finding.",
        "rationale": "No discrepancy remains after exact OL adjudication.",
    }]
    good["findings"] = []
    output_path = ol_path.parent / "output" / "findings.json"
    output_path.write_text(json.dumps(good), encoding="utf-8")
    submit_with_receipt(config, ol_path)
    final = continue_saw_plan(config, Path(plan["plan_path"]))
    aggregate = json.loads(Path(final["aggregate_path"]).read_text(encoding="utf-8"))
    assert aggregate["ol_review_requests"][0]["request_id"] == request_id
    assert aggregate["ol_review_requests"][0]["submitted_request_id"] == "OLR-1"
    assert aggregate["ol_review_requests"][0]["conflict_key"] == request["conflict_key"]
    assert aggregate["ol_review_requests"][0]["conflict_class"] == (
        "NEGATION_OR_POLARITY_CONFLICT"
    )
    assert aggregate["ol_resolutions"][0]["outcome"] == "NO_FINDING"


def test_partitioned_selective_ol_stage_preserves_inherited_request_contracts(
    package_root: Path,
    make_workspace,
) -> None:
    """Every selective-OL request gets one isolated task and exact aggregation."""
    # Maintenance invariant: verse 2 is intentionally unrequested; it must never enter
    # either child manifests or the selective-stage aggregate for requests at 1 and 3.
    root = make_workspace(qualification_status="VALIDATED", verse_max=3)
    _initialize(package_root, root)
    saw_profile = root / "system" / "config" / "workflows" / "saw" / "profile.yml"
    saw_raw = yaml.safe_load(saw_profile.read_text(encoding="utf-8"))
    saw_raw["check_policy"]["rtc"]["original_language"]["source_text_drift_adjudication"] = "ENABLED"
    saw_profile.write_text(yaml.safe_dump(saw_raw, sort_keys=False), encoding="utf-8")
    config = load_ecosystem(root / "ecosystem.yml")

    plan = create_act_task(
        config,
        workflow="saw",
        operation="rtc",
        output_project_id="usWIP",
        contemporary_source_id="usNIVv2",
        scope_value="MAT 1:1-3",
    )
    meaning_path = Path(plan["manifest_path"])
    meaning_manifest = json.loads(meaning_path.read_text(encoding="utf-8"))
    meaning = _meaning_document(meaning_manifest, request_ref="MAT 1:1")
    meaning["ol_review_requests"].append(
        {
            "request_id": "OLR-3",
            "deferred_finding_id": "OL-F-003",
            "target_reference": "MAT 1:3",
            "question": "Resolve the third exact bounded semantic ambiguity from the OL evidence.",
            "reason": "WIP and REFERENCE evidence do not resolve the third issue.",
            "evidence_ids": [meaning_manifest["allowed_evidence_ids"][0]],
            "conflict_class": "PARTICIPANT_IDENTITY_OR_ROLE_CONFLICT",
            "wip_proposition": "The first participant received the message.",
            "reference_proposition": "The second participant received the message.",
            "fundamental_impact": "The core recipient identity differs.",
            "source_dependency": "UNRESOLVED_REQUIRES_ORIGINAL_LANGUAGE",
        }
    )
    (meaning_path.parent / "output" / "findings.json").write_text(
        json.dumps(meaning),
        encoding="utf-8",
    )
    submit_with_receipt(config, meaning_path)

    next_stage = continue_saw_plan(config, Path(plan["plan_path"]))
    assert next_stage["status"] == "NEXT_WORK_UNIT"
    composite = json.loads(Path(plan["plan_path"]).read_text(encoding="utf-8"))
    selective_stage = composite["stages"][-1]
    assert selective_stage["stage"] == "SELECTIVE_OL_ADJUDICATION"
    assert selective_stage["kind"] == "PARTITIONED_PLAN"

    manifests = [
        json.loads(Path(path).read_text(encoding="utf-8"))
        for path in selective_stage["task_manifests"]
    ]
    assert [manifest["scope"] for manifest in manifests] == [
        "MAT 1:1",
        "MAT 1:3",
    ]
    assert [
        len(manifest["review_requirements"]["expected_ol_request_ids"])
        for manifest in manifests
    ] == [1, 1]
    request_ids = [
        manifest["review_requirements"]["expected_ol_request_ids"][0]
        for manifest in manifests
    ]
    assert len(request_ids) == len(set(request_ids)) == 2
    assert [
        manifest["review_requirements"]["expected_ol_requests"][0]["submitted_request_id"]
        for manifest in manifests
    ] == ["OLR-1", "OLR-3"]
    assert all(
        manifest["ol_referral_contract"] == "SAW_OL_REFERRAL_ADMISSION_V1"
        for manifest in manifests
    )
    assert all(
        len(manifest["review_requirements"]["expected_ol_requests"][0]["conflict_key"])
        == 64
        for manifest in manifests
    )
    assert [manifest["stage_case_index"] for manifest in manifests] == [1, 2]
    assert [manifest["stage_case_total"] for manifest in manifests] == [2, 2]
    assert len({manifest["parent_review_portion_id"] for manifest in manifests}) == 1
    assert [
        manifest["review_requirements"]["stage_references"]
        for manifest in manifests
    ] == [["MAT 1:1"], ["MAT 1:3"]]
    assert [manifest["expected_references"] for manifest in manifests] == [
        ["MAT 1:1"], ["MAT 1:3"]
    ]
    assert all(
        not any("rtc-predecessor" in str(row["path"]) for row in manifest["allowed_reads"])
        for manifest in manifests
    )
    assert all(
        any("rtc-predecessor" in str(row["path"]) for row in manifest["governance_inputs"])
        for manifest in manifests
    )

    for index, (manifest, manifest_path_value) in enumerate(
        zip(manifests, selective_stage["task_manifests"], strict=True),
        start=1,
    ):
        requirements = manifest["review_requirements"]
        request = requirements["expected_ol_requests"][0]
        document = {
            "schema_version": "2.0",
            "narrative_language": manifest["narrative_language"],
            "task_id": manifest["task_id"],
            "operation": "rtc",
            "stage": "SELECTIVE_OL_ADJUDICATION",
            "scope": manifest["scope"],
            "focus": None,
            "check_type": None,
            "coverage": {
                "status": "COMPLETE",
                "reviewed_references": list(manifest["expected_references"]),
            },
            "review_receipts": [{
                "receipt_id": f"R-OL-PARTITION-{index}",
                "work_unit_id": requirements["expected_work_unit_ids"][0],
                "task_fingerprint": manifest["task_fingerprint"],
                "reviewed_references": list(manifest["expected_references"]),
                "checks_performed": list(requirements["required_checks"]),
                "evidence_summary": "Reviewed the inherited selective-OL request.",
            }],
            "structural_adjudications": [],
            "ol_resolutions": [{
                "request_id": request["request_id"],
                "target_reference": request["target_reference"],
                "outcome": "NO_FINDING",
                "original_language_evidence": "The routed Greek evidence resolves the inherited question.",
                "rationale": "No discrepancy remains after exact OL adjudication.",
            }],
            "findings": [],
        }
        manifest_path = Path(manifest_path_value)
        (manifest_path.parent / "output" / "findings.json").write_text(
            json.dumps(document), encoding="utf-8"
        )
        submit_with_receipt(config, manifest_path)

    store = JobStore(root, root / "ecosystem.yml")
    job = store.load_job(str(composite["job_id"]), tool="saw")
    runtime_config = load_ecosystem(store.ensure_runtime_files(job))
    aggregate = aggregate_act_plan(runtime_config, Path(selective_stage["plan_path"]))
    assert aggregate["coverage"]["reviewed_references"] == ["MAT 1:1", "MAT 1:3"]
    assert aggregate["resolved_ol_request_ids"] == request_ids


def test_operator_approved_saw_preview_is_the_runtime_partition_plan(package_root: Path, make_workspace) -> None:
    """Meaning RTC must execute the exact work units approved before Run creation."""
    root = make_workspace(qualification_status="VALIDATED", verse_max=3)
    _initialize(package_root, root)
    store = JobStore(root, root / "ecosystem.yml")
    job = next(item for item in store.bootstrap_default_jobs() if item.tool == "saw")
    run = store.create_run(job, operation="rtc", scope="MAT 1:1-3")
    config = load_ecosystem(store.ensure_runtime_files(job))
    compiled = compile_project_scope(
        config, config.project(job.bindings["wip"]), parse_scope("MAT 1:1-3")
    )
    approved = {
        "schema_version": "1.2",
        "plan_id": "SAW-RTC-MAT-APPROVED",
        "plan_fingerprint": "a" * 64,
        "workflow_id": "saw",
        "operation": "rtc",
        "operator_scope": "MAT 1:1-3",
        "project_id": job.bindings["wip"],
        "approval_status": "OPERATOR_APPROVED",
        "approved_job_id": job.job_id,
        "approved_run_id": run.run_id,
        "shared_hashes": {
            "resource_sha256": compiled["resource_sha256"],
            "compiled_files_sha256": compiled["compiled_files_sha256"],
            "effective_vrs_sha256": compiled["effective_vrs"]["effective_sha256"],
            "structure_policy_sha256": compiled["structure_policy"]["effective_sha256"],
        },
        "units": [
            {
                "unit_id": "SAW-RTC-MAT-APPROVED-U001",
                "primary_scope": "MAT 1:1-2",
                "primary_references": ["MAT 1:1", "MAT 1:2"],
                "context_before": [],
                "context_after": ["MAT 1:3"],
            },
            {
                "unit_id": "SAW-RTC-MAT-APPROVED-U002",
                "primary_scope": "MAT 1:3",
                "primary_references": ["MAT 1:3"],
                "context_before": ["MAT 1:2"],
                "context_after": [],
            },
        ],
    }
    approved_path = run.root / "plans" / "APPROVED-WORK-UNITS.json"
    approved_path.write_text(json.dumps(approved), encoding="utf-8")
    run = store.update_run(run, approved_work_plan_path=str(approved_path))

    result = create_act_task(
        config,
        workflow="saw",
        operation="rtc",
        output_project_id=job.bindings["wip"],
        contemporary_source_id=job.bindings["reference"],
        scope_value=run.scope,
        job_id=job.job_id,
        run_id=run.run_id,
    )

    assert result["status"] == "COMPOSITE"
    assert result["current_stage"] == "REFERENCE_TEXT_COMPARISON"
    assert result["approved_work_plan_fingerprint"] == "a" * 64
    stage_plan = json.loads(Path(result["stages"][0]["plan_path"]).read_text(encoding="utf-8"))
    assert [item["scope"] for item in stage_plan["work_units"]] == ["MAT 1:1-2", "MAT 1:3"]
    assert [item["review_portion_index"] for item in stage_plan["work_units"]] == [1, 2]
    assert [item["review_portion_total"] for item in stage_plan["work_units"]] == [2, 2]
    assert [item["review_portion_scope"] for item in stage_plan["work_units"]] == [
        "MAT 1:1-2",
        "MAT 1:3",
    ]
    manifests = [json.loads(Path(item["manifest_path"]).read_text(encoding="utf-8")) for item in stage_plan["work_units"]]
    assert [item["work_unit_id"] for item in manifests] == [
        "SAW-RTC-MAT-APPROVED-U001", "SAW-RTC-MAT-APPROVED-U002"
    ]
    assert [item["review_portion_id"] for item in manifests] == [
        "SAW-RTC-MAT-APPROVED-U001",
        "SAW-RTC-MAT-APPROVED-U002",
    ]
    assert [item["review_portion_index"] for item in manifests] == [1, 2]
    assert [item["review_portion_total"] for item in manifests] == [2, 2]


def test_discontinuous_rtc_run_executes_only_its_approved_portions(
    package_root: Path,
    make_workspace,
) -> None:
    """A separated same-book Run preserves its exact planned chapters into ACT tasks."""
    root = make_workspace(qualification_status="VALIDATED", verse_max=1)
    scripture = (
        "\\id MAT Fixture\n\\c 1\n\\p\n\\v 1 Chapter one.\n"
        "\\c 3\n\\p\n\\v 1 Chapter three.\n"
    )
    for project in storage_layout(root).projects_root.iterdir():
        path = project / "41MAT.SFM"
        if path.is_file():
            path.write_text(scripture, encoding="utf-8")
    for name in ("eng.vrs", "org.vrs"):
        (root / "system" / "resources" / "scripture" / name).write_text(
            "MAT 1:1 3:1\n",
            encoding="utf-8",
        )
    _initialize(package_root, root)
    store = JobStore(root, root / "ecosystem.yml")
    job = next(item for item in store.bootstrap_default_jobs() if item.tool == "saw")
    run = store.create_run(job, operation="rtc", scope="MAT 1; MAT 3")
    runtime_settings = store.ensure_runtime_files(job)
    preview_path = run.root / "plans" / "PREVIEW.json"
    env = dict(os.environ)
    env["PYTHONPATH"] = str(package_root / "system" / "src")
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "sage.cli",
            "--settings",
            str(runtime_settings),
            "--json",
            "workflow",
            "plan",
            "--workflow",
            "saw",
            "--operation",
            "rtc",
            "--scope",
            run.scope,
            "--output",
            str(preview_path),
        ],
        text=True,
        capture_output=True,
        env=env,
        check=False,
        timeout=40,
    )
    assert result.returncode == 0, result.stderr + result.stdout
    approved = json.loads(result.stdout)
    approved.update({
        "approval_status": "OPERATOR_APPROVED",
        "approved_job_id": job.job_id,
        "approved_run_id": run.run_id,
    })
    approved_path = run.root / "plans" / "APPROVED-WORK-UNITS.json"
    approved_path.write_text(json.dumps(approved), encoding="utf-8")
    store.update_run(run, approved_work_plan_path=str(approved_path))

    composite = create_act_task(
        load_ecosystem(store.ensure_runtime_files(job)),
        workflow="saw",
        operation="rtc",
        output_project_id=job.bindings["wip"],
        contemporary_source_id=job.bindings["reference"],
        scope_value=run.scope,
        job_id=job.job_id,
        run_id=run.run_id,
    )

    stage = json.loads(Path(composite["stages"][0]["plan_path"]).read_text(encoding="utf-8"))
    assert [unit["scope"] for unit in stage["work_units"]] == ["MAT 1:1", "MAT 3:1"]
    assert [
        json.loads(Path(unit["manifest_path"]).read_text(encoding="utf-8"))["expected_references"]
        for unit in stage["work_units"]
    ] == [["MAT 1:1"], ["MAT 3:1"]]


def test_partitioned_rtc_aggregate_preserves_source_text_issues(
    package_root: Path,
    make_workspace,
) -> None:
    """A missing REFERENCE coordinate survives the partition-stage aggregation boundary."""
    root = make_workspace(qualification_status="VALIDATED", verse_max=2)
    reference_file = storage_layout(root).projects_root / "usNIVv2" / "41MAT.SFM"
    reference_file.write_text(
        "\n".join(
            line for line in reference_file.read_text(encoding="utf-8").splitlines()
            if not line.startswith("\\v 2 ")
        ) + "\n",
        encoding="utf-8",
    )
    _initialize(package_root, root)
    store = JobStore(root, root / "ecosystem.yml")
    job = next(item for item in store.bootstrap_default_jobs() if item.tool == "saw")
    run = store.create_run(job, operation="rtc", scope="MAT 1:1-2")
    config = load_ecosystem(store.ensure_runtime_files(job))
    compiled = compile_project_scope(
        config,
        config.project(job.bindings["wip"]),
        parse_scope(run.scope),
    )
    approved = {
        "schema_version": "1.2",
        "plan_id": "SAW-RTC-MAT-SOURCE-GAP",
        "plan_fingerprint": "f" * 64,
        "workflow_id": "saw",
        "operation": "rtc",
        "operator_scope": run.scope,
        "project_id": job.bindings["wip"],
        "approval_status": "OPERATOR_APPROVED",
        "approved_job_id": job.job_id,
        "approved_run_id": run.run_id,
        "shared_hashes": {
            "resource_sha256": compiled["resource_sha256"],
            "compiled_files_sha256": compiled["compiled_files_sha256"],
            "effective_vrs_sha256": compiled["effective_vrs"]["effective_sha256"],
            "structure_policy_sha256": compiled["structure_policy"]["effective_sha256"],
        },
        "units": [
            {
                "unit_id": "SAW-RTC-MAT-SOURCE-GAP-U001",
                "primary_scope": "MAT 1:1",
                "primary_references": ["MAT 1:1"],
                "context_before": [],
                "context_after": [],
            },
            {
                "unit_id": "SAW-RTC-MAT-SOURCE-GAP-U002",
                "primary_scope": "MAT 1:2",
                "primary_references": ["MAT 1:2"],
                "context_before": [],
                "context_after": [],
            },
        ],
    }
    approved_path = run.root / "plans" / "APPROVED-WORK-UNITS.json"
    approved_path.write_text(json.dumps(approved), encoding="utf-8")
    store.update_run(run, approved_work_plan_path=str(approved_path))

    composite = create_act_task(
        config,
        workflow="saw",
        operation="rtc",
        output_project_id=job.bindings["wip"],
        contemporary_source_id=job.bindings["reference"],
        scope_value=run.scope,
        job_id=job.job_id,
        run_id=run.run_id,
    )
    stage_plan_path = Path(composite["stages"][0]["plan_path"])
    stage_plan = json.loads(stage_plan_path.read_text(encoding="utf-8"))
    for unit in stage_plan["work_units"]:
        manifest_path = Path(unit["manifest_path"])
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        (manifest_path.parent / "output/findings.json").write_text(
            json.dumps(_meaning_document(manifest)),
            encoding="utf-8",
        )
        submit_with_receipt(config, manifest_path)

    aggregate = aggregate_act_plan(config, stage_plan_path)

    assert aggregate["source_comparison_status"] == "COMPLETE_WITH_STRUCTURE_PROBLEMS"
    assert [row["reference"] for row in aggregate["source_text_issues"]] == ["MAT 1:2"]


@pytest.mark.parametrize(
    ("planner_version", "expected_reference", "unexpected_reference"),
    (
        (RTC_PLANNER_VERSION, "\\v 2 ", "\\v 3 "),
        (LEGACY_RTC_PLANNER_VERSION, "\\v 3 ", "\\v 2 "),
    ),
)
def test_rtc_task_routes_reference_by_its_persisted_planner_version(
    package_root: Path,
    make_workspace,
    planner_version: str,
    expected_reference: str,
    unexpected_reference: str,
) -> None:
    """V5 uses canonical VRS correlation while a resumed V4 task stays exact-local."""
    root = make_workspace(qualification_status="VALIDATED", verse_max=3)
    projects_root = storage_layout(root).projects_root
    (projects_root / "usWIP" / "custom.vrs").write_text(
        "MAT 1:3 = MAT 1:2\n",
        encoding="utf-8",
    )
    settings = root / "ecosystem.yml"
    settings_data = yaml.safe_load(settings.read_text(encoding="utf-8"))
    settings_data["projects"]["usWIP"]["versification"]["custom_file"] = "custom.vrs"
    settings.write_text(yaml.safe_dump(settings_data, sort_keys=False), encoding="utf-8")
    _initialize(package_root, root)
    store = JobStore(root, settings)
    job = next(item for item in store.bootstrap_default_jobs() if item.tool == "saw")
    run = store.create_run(job, operation="rtc", scope="MAT 1:3")
    config = load_ecosystem(store.ensure_runtime_files(job))

    task = create_act_task(
        config,
        workflow="saw",
        operation="rtc",
        output_project_id=job.bindings["wip"],
        contemporary_source_id=job.bindings["reference"],
        scope_value=run.scope,
        auto_partition=False,
        parent_plan_id="RTC-MAT-PERSISTED-PLANNER",
        work_unit_id="RTC-MAT-U001",
        job_id=job.job_id,
        run_id=run.run_id,
        rtc_stage="REFERENCE_TEXT_COMPARISON",
        rtc_planner_version=planner_version,
    )

    manifest_path = Path(task["manifest_path"])
    reference_sfm = (manifest_path.parent / "packet" / "reference.sfm").read_text(
        encoding="utf-8"
    )
    assert expected_reference in reference_sfm
    assert unexpected_reference not in reference_sfm
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["rtc_planner_version"] == planner_version
    if planner_version == RTC_PLANNER_VERSION:
        assert manifest["rtc_alignment"]["canonical_atoms"] == ["MAT 1:2"]
        assert manifest["rtc_alignment"]["reference_local_spans"] == ["MAT 1:2"]
    else:
        assert manifest["rtc_alignment"] is None


@pytest.mark.parametrize(
    ("planner_version", "expected_reference"),
    (
        (RTC_PLANNER_VERSION, "\\v 2 "),
        (LEGACY_RTC_PLANNER_VERSION, "\\v 3 "),
    ),
)
def test_approved_rtc_plan_resumes_under_its_frozen_planner_without_mutation(
    package_root: Path,
    make_workspace,
    planner_version: str,
    expected_reference: str,
) -> None:
    """Approval preserves both V5/V4 routing identity and the exact stored plan bytes."""
    root = make_workspace(qualification_status="VALIDATED", verse_max=3)
    projects_root = storage_layout(root).projects_root
    (projects_root / "usWIP" / "custom.vrs").write_text(
        "MAT 1:3 = MAT 1:2\n",
        encoding="utf-8",
    )
    settings = root / "ecosystem.yml"
    settings_data = yaml.safe_load(settings.read_text(encoding="utf-8"))
    settings_data["projects"]["usWIP"]["versification"]["custom_file"] = "custom.vrs"
    settings.write_text(yaml.safe_dump(settings_data, sort_keys=False), encoding="utf-8")
    _initialize(package_root, root)
    store = JobStore(root, settings)
    job = next(item for item in store.bootstrap_default_jobs() if item.tool == "saw")
    run = store.create_run(job, operation="rtc", scope="MAT 1:3")
    approved = _plan_json(
        package_root,
        root,
        workflow="saw",
        operation="rtc",
        scope=run.scope,
    )
    approved.update({
        "approval_status": "OPERATOR_APPROVED",
        "approved_job_id": job.job_id,
        "approved_run_id": run.run_id,
    })
    if planner_version == LEGACY_RTC_PLANNER_VERSION:
        approved["rtc_planner"].update({
            "version": LEGACY_RTC_PLANNER_VERSION,
            "reference_correlation": "EXACT_WIP_SCRIPTURE_RANGE",
        })
        for unit in approved["units"]:
            package = unit["rtc_package"]
            package["projection"] = LEGACY_RTC_PLANNER_VERSION
            package["source_spans"]["REFERENCE"] = ["MAT 1:3"]
            package.pop("alignment", None)
    approved_path = run.root / "plans" / "APPROVED-WORK-UNITS.json"
    approved_path.parent.mkdir(parents=True, exist_ok=True)
    approved_path.write_text(json.dumps(approved, sort_keys=True), encoding="utf-8")
    approved_bytes = approved_path.read_bytes()
    store.update_run(run, approved_work_plan_path=str(approved_path))
    config = load_ecosystem(store.ensure_runtime_files(job))

    composite = create_act_task(
        config,
        workflow="saw",
        operation="rtc",
        output_project_id=job.bindings["wip"],
        contemporary_source_id=job.bindings["reference"],
        scope_value=run.scope,
        job_id=job.job_id,
        run_id=run.run_id,
    )

    manifest_path = Path(composite["manifest_path"])
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    reference_sfm = (manifest_path.parent / "packet" / "reference.sfm").read_text(
        encoding="utf-8"
    )
    assert expected_reference in reference_sfm
    assert manifest["rtc_planner_version"] == planner_version
    assert approved_path.read_bytes() == approved_bytes


def test_cross_chapter_approved_review_portion_creates_exact_rtc_task(
    package_root: Path,
    make_workspace,
) -> None:
    """A valid cross-chapter review portion must not be parsed as raw coverage shorthand."""
    root = make_workspace(qualification_status="VALIDATED", verse_max=2)
    _write_two_chapter_mat_fixture(root)
    _initialize(package_root, root)
    store = JobStore(root, root / "ecosystem.yml")
    job = next(item for item in store.bootstrap_default_jobs() if item.tool == "saw")
    run = store.create_run(job, operation="rtc", scope="MAT 1:1-2:2")
    config = load_ecosystem(store.ensure_runtime_files(job))
    compiled = compile_project_scope(
        config,
        config.project(job.bindings["wip"]),
        parse_scope("MAT 1:1-2:2"),
    )
    atoms = ["MAT 1:1", "MAT 1:2", "MAT 2:1", "MAT 2:2"]
    approved = {
        "schema_version": "1.2",
        "plan_id": "SAW-RTC-MAT-CROSS-CHAPTER",
        "plan_fingerprint": "c" * 64,
        "workflow_id": "saw",
        "operation": "rtc",
        "operator_scope": "MAT 1:1-2:2",
        "project_id": job.bindings["wip"],
        "approval_status": "OPERATOR_APPROVED",
        "approved_job_id": job.job_id,
        "approved_run_id": run.run_id,
        "shared_hashes": {
            "resource_sha256": compiled["resource_sha256"],
            "compiled_files_sha256": compiled["compiled_files_sha256"],
            "effective_vrs_sha256": compiled["effective_vrs"]["effective_sha256"],
            "structure_policy_sha256": compiled["structure_policy"]["effective_sha256"],
        },
        "units": [
            {
                "unit_id": "SAW-RTC-MAT-CROSS-CHAPTER-U001",
                "primary_scope": "MAT 1:1-2:2",
                "primary_references": atoms,
                "primary_coverage_atoms": atoms,
                "context_before": [],
                "context_after": [],
            }
        ],
    }
    approved_path = run.root / "plans" / "APPROVED-WORK-UNITS.json"
    approved_path.write_text(json.dumps(approved), encoding="utf-8")
    store.update_run(run, approved_work_plan_path=str(approved_path))

    result = create_act_task(
        config,
        workflow="saw",
        operation="rtc",
        output_project_id=job.bindings["wip"],
        contemporary_source_id=job.bindings["reference"],
        scope_value="MAT 1:1-2:2",
        job_id=job.job_id,
        run_id=run.run_id,
    )

    manifest = json.loads(Path(result["task_manifests"][0]).read_text(encoding="utf-8"))
    assert manifest["scope"] == "MAT 1:1-2:2"
    assert manifest["review_portion_scope"] == "MAT 1:1-2:2"
    assert manifest["expected_references"] == atoms


def test_cross_chapter_structural_stage_keeps_scripture_atom_order(
    package_root: Path,
    make_workspace,
) -> None:
    """Structural-stage deduplication must not lexically reorder verse coordinates."""
    root = make_workspace(qualification_status="VALIDATED", verse_max=12)
    _write_two_chapter_mat_fixture(root, chapter_one_max=12)
    projects_root = storage_layout(root).projects_root
    (projects_root / "usWIP" / "custom.vrs").write_text(
        "#! &MAT 1:1-12 = MAT 1:1\n",
        encoding="utf-8",
    )
    # The REFERENCE side of the equivalence group has no text, so code cannot decide it.
    reference_text = projects_root / "usNIVv2" / "41MAT.SFM"
    reference_text.write_text(
        reference_text.read_text(encoding="utf-8").replace("\\v 1 Chapter one, verse 1.\n", "\\v 1\n", 1),
        encoding="utf-8",
    )
    settings = root / "ecosystem.yml"
    settings_data = yaml.safe_load(settings.read_text(encoding="utf-8"))
    settings_data["projects"]["usWIP"]["versification"]["custom_file"] = "custom.vrs"
    settings.write_text(yaml.safe_dump(settings_data, sort_keys=False), encoding="utf-8")
    _initialize(package_root, root)
    store = JobStore(root, root / "ecosystem.yml")
    job = next(item for item in store.bootstrap_default_jobs() if item.tool == "saw")
    run = store.create_run(job, operation="rtc", scope="MAT 1:1-2:2")
    config = load_ecosystem(store.ensure_runtime_files(job))
    compiled = compile_project_scope(
        config,
        config.project(job.bindings["wip"]),
        parse_scope("MAT 1:1-2:2"),
    )
    atoms = [
        "MAT 1:1",
        "MAT 1:2",
        "MAT 1:3",
        "MAT 1:4",
        "MAT 1:5",
        "MAT 1:6",
        "MAT 1:7",
        "MAT 1:8",
        "MAT 1:9",
        "MAT 1:10",
        "MAT 1:11",
        "MAT 1:12",
        "MAT 2:1",
        "MAT 2:2",
    ]
    approved = {
        "schema_version": "1.2",
        "plan_id": "SAW-RTC-MAT-CROSS-CHAPTER-STRUCTURAL",
        "plan_fingerprint": "e" * 64,
        "workflow_id": "saw",
        "operation": "rtc",
        "operator_scope": "MAT 1:1-2:2",
        "project_id": job.bindings["wip"],
        "approval_status": "OPERATOR_APPROVED",
        "approved_job_id": job.job_id,
        "approved_run_id": run.run_id,
        "shared_hashes": {
            "resource_sha256": compiled["resource_sha256"],
            "compiled_files_sha256": compiled["compiled_files_sha256"],
            "effective_vrs_sha256": compiled["effective_vrs"]["effective_sha256"],
            "structure_policy_sha256": compiled["structure_policy"]["effective_sha256"],
        },
        "units": [
            {
                "unit_id": "SAW-RTC-MAT-CROSS-CHAPTER-STRUCTURAL-U001",
                "primary_scope": "MAT 1:1-2:2",
                "primary_references": atoms,
                "primary_coverage_atoms": atoms,
                "context_before": [],
                "context_after": [],
            }
        ],
    }
    approved_path = run.root / "plans" / "APPROVED-WORK-UNITS.json"
    approved_path.write_text(json.dumps(approved), encoding="utf-8")
    store.update_run(run, approved_work_plan_path=str(approved_path))

    result = create_act_task(
        config,
        workflow="saw",
        operation="rtc",
        output_project_id=job.bindings["wip"],
        contemporary_source_id=job.bindings["reference"],
        scope_value="MAT 1:1-2:2",
        job_id=job.job_id,
        run_id=run.run_id,
    )

    assert result["current_stage"] == "STRUCTURAL_ADJUDICATION"
    manifest = json.loads(Path(result["manifest_path"]).read_text(encoding="utf-8"))
    assert manifest["expected_references"] == atoms[:12]


def test_failed_approved_stage_creation_rolls_back_unregistered_children(
    package_root: Path,
    make_workspace,
) -> None:
    """A later child failure must not leave earlier stage tasks or controls behind."""
    root = make_workspace(qualification_status="VALIDATED", verse_max=3)
    _initialize(package_root, root)
    store = JobStore(root, root / "ecosystem.yml")
    job = next(item for item in store.bootstrap_default_jobs() if item.tool == "saw")
    run = store.create_run(job, operation="rtc", scope="MAT 1:1-3")
    config = load_ecosystem(store.ensure_runtime_files(job))
    compiled = compile_project_scope(
        config,
        config.project(job.bindings["wip"]),
        parse_scope("MAT 1:1-3"),
    )
    approved = {
        "schema_version": "1.2",
        "plan_id": "SAW-RTC-MAT-ROLLBACK",
        "plan_fingerprint": "d" * 64,
        "workflow_id": "saw",
        "operation": "rtc",
        "operator_scope": "MAT 1:1-3",
        "project_id": job.bindings["wip"],
        "approval_status": "OPERATOR_APPROVED",
        "approved_job_id": job.job_id,
        "approved_run_id": run.run_id,
        "shared_hashes": {
            "resource_sha256": compiled["resource_sha256"],
            "compiled_files_sha256": compiled["compiled_files_sha256"],
            "effective_vrs_sha256": compiled["effective_vrs"]["effective_sha256"],
            "structure_policy_sha256": compiled["structure_policy"]["effective_sha256"],
        },
        "units": [
            {
                "unit_id": "SAW-RTC-MAT-ROLLBACK-U001",
                "primary_scope": "MAT 1:1",
                "primary_references": ["MAT 1:1"],
                "context_before": [],
                "context_after": ["MAT 1:2"],
            },
            {
                "unit_id": "SAW-RTC-MAT-ROLLBACK-U002",
                "primary_scope": "MAT 1:2-3",
                "primary_references": ["MAT 1:2", "MAT 1:3"],
                "context_before": ["MAT 1:1"],
                "context_after": ["MAT 1:3"],
            },
        ],
    }
    approved_path = run.root / "plans" / "APPROVED-WORK-UNITS.json"
    approved_path.write_text(json.dumps(approved), encoding="utf-8")
    store.update_run(run, approved_work_plan_path=str(approved_path))

    with pytest.raises(ValidationError, match="Context-after references must follow"):
        create_act_task(
            config,
            workflow="saw",
            operation="rtc",
            output_project_id=job.bindings["wip"],
            contemporary_source_id=job.bindings["reference"],
            scope_value="MAT 1:1-3",
            job_id=job.job_id,
            run_id=run.run_id,
        )

    task_root = run.root / "tasks"
    assert not task_root.exists() or not list(task_root.iterdir())
    control_root = config.workflow("saw").state_root / "act-tasks"
    assert not control_root.exists() or not list(control_root.glob("*.json"))


def test_stage_case_cannot_cross_two_approved_review_portions() -> None:
    """A single structural/source case must have exactly one approved parent."""
    portions = [
        {
            "review_portion_id": "SAW-RTC-JHN-U004",
            "review_portion_index": 4,
            "review_portion_total": 19,
            "review_portion_scope": "JHN 5:1-20",
        },
        {
            "review_portion_id": "SAW-RTC-JHN-U005",
            "review_portion_index": 5,
            "review_portion_total": 19,
            "review_portion_scope": "JHN 5:21-47",
        },
    ]

    with pytest.raises(ValidationError) as caught:
        _review_portion_for_reference(portions, "JHN 5:20-21")

    assert caught.value.code == "SAW_STAGE_CASE_PORTION_MISMATCH"


def test_new_rtc_approved_plan_becomes_stale_when_reference_changes(
    package_root: Path,
    make_workspace,
) -> None:
    """Current RTC approval fingerprints REF as well as both boundary streams."""
    root = make_workspace(qualification_status="VALIDATED", verse_max=3)
    _initialize(package_root, root)
    store = JobStore(root, root / "ecosystem.yml")
    job = next(item for item in store.bootstrap_default_jobs() if item.tool == "saw")
    run = store.create_run(job, operation="rtc", scope="MAT 1:1-3")
    runtime_settings = store.ensure_runtime_files(job)
    env = dict(os.environ)
    env["PYTHONPATH"] = str(package_root / "system" / "src")
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    preview_path = run.root / "plans" / "PREVIEW.json"
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "sage.cli",
            "--settings",
            str(runtime_settings),
            "--json",
            "workflow",
            "plan",
            "--workflow",
            "saw",
            "--operation",
            "rtc",
            "--scope",
            run.scope,
            "--output",
            str(preview_path),
        ],
        text=True,
        capture_output=True,
        env=env,
        check=False,
        timeout=40,
    )
    assert result.returncode == 0, result.stderr + result.stdout
    approved = json.loads(result.stdout)
    approved.update({
        "approval_status": "OPERATOR_APPROVED",
        "approved_job_id": job.job_id,
        "approved_run_id": run.run_id,
    })
    approved_path = run.root / "plans" / "APPROVED-WORK-UNITS.json"
    approved_path.write_text(json.dumps(approved), encoding="utf-8")
    store.update_run(run, approved_work_plan_path=str(approved_path))

    reference_file = storage_layout(root).projects_root / job.bindings["reference"] / "41MAT.SFM"
    reference_file.write_text(
        reference_file.read_text(encoding="utf-8") + "\\p Revised reference metadata.\n",
        encoding="utf-8",
    )
    config = load_ecosystem(store.ensure_runtime_files(job))

    with pytest.raises(ValidationError) as error:
        create_act_task(
            config,
            workflow="saw",
            operation="rtc",
            output_project_id=job.bindings["wip"],
            contemporary_source_id=job.bindings["reference"],
            scope_value=run.scope,
            job_id=job.job_id,
            run_id=run.run_id,
        )
    assert error.value.code == "SAW_APPROVED_PLAN_STALE"


@pytest.mark.parametrize(
    ("bridge_wip", "bridge_reference"),
    ((True, False), (False, True), (True, True)),
)
def test_operator_approved_saw_plan_reconciles_verse_bridge_coordinates(
    package_root: Path,
    make_workspace,
    bridge_wip: bool,
    bridge_reference: bool,
) -> None:
    """Route every WIP/REFERENCE bridge shape into the primary bridge-check contract."""
    root = make_workspace(qualification_status="VALIDATED", verse_max=3)
    projects_root = storage_layout(root).projects_root
    bridged_text = (
        "\\id MAT Fixture\n\\c 1\n\\p\n"
        "\\v 1-2 Bridged verses.\n\\v 3 Verse 3.\n"
    )
    if bridge_wip:
        (projects_root / "usWIP" / "41MAT.SFM").write_text(
            bridged_text,
            encoding="utf-8",
        )
    if bridge_reference:
        (projects_root / "usNIVv2" / "41MAT.SFM").write_text(
            bridged_text,
            encoding="utf-8",
        )
    _initialize(package_root, root)
    store = JobStore(root, root / "ecosystem.yml")
    job = next(item for item in store.bootstrap_default_jobs() if item.tool == "saw")
    run = store.create_run(job, operation="rtc", scope="MAT 1:1-3")
    config = load_ecosystem(store.ensure_runtime_files(job))
    compiled = compile_project_scope(
        config, config.project(job.bindings["wip"]), parse_scope(run.scope)
    )
    approved = {
        "schema_version": "1.2",
        "plan_id": "SAW-RTC-MAT-BRIDGE-APPROVED",
        "plan_fingerprint": "b" * 64,
        "workflow_id": "saw",
        "operation": "rtc",
        "operator_scope": run.scope,
        "project_id": job.bindings["wip"],
        "approval_status": "OPERATOR_APPROVED",
        "approved_job_id": job.job_id,
        "approved_run_id": run.run_id,
        "shared_hashes": {
            "resource_sha256": compiled["resource_sha256"],
            "compiled_files_sha256": compiled["compiled_files_sha256"],
            "effective_vrs_sha256": compiled["effective_vrs"]["effective_sha256"],
            "structure_policy_sha256": compiled["structure_policy"]["effective_sha256"],
        },
        "units": [{
            "unit_id": "SAW-RTC-MAT-BRIDGE-APPROVED-U001",
            "primary_scope": run.scope,
            "primary_references": (
                ["MAT 1:1-2", "MAT 1:3"]
                if bridge_wip
                else ["MAT 1:1", "MAT 1:2", "MAT 1:3"]
            ),
            "context_before": [],
            "context_after": [],
        }],
    }
    approved_path = run.root / "plans" / "APPROVED-WORK-UNITS.json"
    approved_path.write_text(json.dumps(approved), encoding="utf-8")
    store.update_run(run, approved_work_plan_path=str(approved_path))

    result = create_act_task(
        config,
        workflow="saw",
        operation="rtc",
        output_project_id=job.bindings["wip"],
        contemporary_source_id=job.bindings["reference"],
        scope_value=run.scope,
        job_id=job.job_id,
        run_id=run.run_id,
    )

    assert result["status"] == "COMPOSITE"
    assert result["approved_work_plan_fingerprint"] == "b" * 64
    manifest_path = Path(result["stages"][0]["manifest_path"])
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["review_portion_id"] == "SAW-RTC-MAT-BRIDGE-APPROVED-U001"
    assert manifest["review_portion_index"] == 1
    assert manifest["review_portion_total"] == 1
    if result["current_stage"] == "STRUCTURAL_ADJUDICATION":
        assert manifest["parent_review_portion_id"] == manifest["review_portion_id"]
        assert manifest["stage_case_index"] == 1
        assert manifest["stage_case_total"] == 1
    required_checks = manifest["review_requirements"]["required_checks"]
    # Bridge mapping is decided in code from the WIP/REFERENCE alignment; the model checks bridge content.
    assert "VERSE_BRIDGE_MAPPING" not in required_checks
    assert "VERSE_BRIDGE_CONTENT" in required_checks
    assert "CROSS_REFERENCE" in required_checks
    act_text = (manifest_path.parent / "ACT.md").read_text(encoding="utf-8")
    assert "check the complete bridged text" in act_text
    assert "Review every WIP and Reference cross-reference span" in act_text
    assert "Canonical report narrative MUST use the Job-owned language tag `en`" in act_text



def test_structural_stage_covers_only_candidate_coordinates(package_root: Path, make_workspace) -> None:
    """Structural adjudication must use candidate coordinates rather than claiming parent RTC coverage."""
    root = make_workspace(qualification_status="VALIDATED", verse_max=3)
    (storage_layout(root).projects_root / "usWIP/custom.vrs").write_text("#! &MAT 1:2-3 = MAT 1:2\n", encoding="utf-8")
    reference_text = storage_layout(root).projects_root / "usNIVv2/41MAT.SFM"
    reference_text.write_text(
        "\n".join(
            "\\v 2" if line.startswith("\\v 2 ") else line
            for line in reference_text.read_text(encoding="utf-8").splitlines()
        ) + "\n",
        encoding="utf-8",
    )
    settings = root / "ecosystem.yml"
    settings_data = yaml.safe_load(settings.read_text(encoding="utf-8"))
    settings_data["projects"]["usWIP"]["versification"]["custom_file"] = "custom.vrs"
    settings.write_text(yaml.safe_dump(settings_data, sort_keys=False), encoding="utf-8")
    _initialize(package_root, root)
    config = load_ecosystem(root / "ecosystem.yml")
    plan = create_act_task(
        config, workflow="saw", operation="rtc", output_project_id="usWIP",
        contemporary_source_id="usNIVv2", scope_value="MAT 1:1-3",
    )
    assert plan["current_stage"] == "STRUCTURAL_ADJUDICATION"
    manifest = json.loads(Path(plan["manifest_path"]).read_text(encoding="utf-8"))
    assert manifest["scope"] == "MAT 1:1-3"
    assert manifest["expected_references"] == ["MAT 1:2", "MAT 1:3"]
    [candidate_id] = manifest["structural_candidate_ids"]
    # Plan-global identity is derived from the VRS mapping, not a per-unit counter.
    assert candidate_id.startswith("VRS-") and len(candidate_id) == 14


def test_vrs_candidate_crossing_approved_portions_is_reported_without_blocking(
    package_root: Path,
    make_workspace,
) -> None:
    """VRS metadata outside WIP evidence cannot block or join RTC portions."""
    root = make_workspace(qualification_status="VALIDATED", verse_max=6)
    projects_root = storage_layout(root).projects_root
    (projects_root / "usWIP" / "custom.vrs").write_text(
        "#! &MAT 1:0-5 = MAT 1:1\n",
        encoding="utf-8",
    )
    settings = root / "ecosystem.yml"
    settings_data = yaml.safe_load(settings.read_text(encoding="utf-8"))
    settings_data["projects"]["usWIP"]["versification"]["custom_file"] = "custom.vrs"
    settings.write_text(yaml.safe_dump(settings_data, sort_keys=False), encoding="utf-8")
    _initialize(package_root, root)

    store = JobStore(root, root / "ecosystem.yml")
    job = next(item for item in store.bootstrap_default_jobs() if item.tool == "saw")
    run = store.create_run(job, operation="rtc", scope="MAT 1")
    config = load_ecosystem(store.ensure_runtime_files(job))
    compiled = compile_project_scope(
        config,
        config.project(job.bindings["wip"]),
        parse_scope(run.scope),
    )
    approved = {
        "schema_version": "1.2",
        "plan_id": "SAW-RTC-MAT-VRS-REPORT-ONLY",
        "plan_fingerprint": "v" * 64,
        "workflow_id": "saw",
        "operation": "rtc",
        "operator_scope": run.scope,
        "project_id": job.bindings["wip"],
        "approval_status": "OPERATOR_APPROVED",
        "approved_job_id": job.job_id,
        "approved_run_id": run.run_id,
        "shared_hashes": {
            "resource_sha256": compiled["resource_sha256"],
            "compiled_files_sha256": compiled["compiled_files_sha256"],
            "effective_vrs_sha256": compiled["effective_vrs"]["effective_sha256"],
            "structure_policy_sha256": compiled["structure_policy"]["effective_sha256"],
        },
        "units": [
            {
                "unit_id": "SAW-RTC-MAT-VRS-REPORT-ONLY-U001",
                "primary_scope": "MAT 1:1-3",
                "primary_references": ["MAT 1:1", "MAT 1:2", "MAT 1:3"],
                "context_before": [],
                "context_after": [],
            },
            {
                "unit_id": "SAW-RTC-MAT-VRS-REPORT-ONLY-U002",
                "primary_scope": "MAT 1:4-6",
                "primary_references": ["MAT 1:4", "MAT 1:5", "MAT 1:6"],
                "context_before": [],
                "context_after": [],
            },
        ],
    }
    approved_path = run.root / "plans" / "APPROVED-WORK-UNITS.json"
    approved_path.write_text(json.dumps(approved), encoding="utf-8")
    store.update_run(run, approved_work_plan_path=str(approved_path))

    result = create_act_task(
        config,
        workflow="saw",
        operation="rtc",
        output_project_id=job.bindings["wip"],
        contemporary_source_id=job.bindings["reference"],
        scope_value=run.scope,
        job_id=job.job_id,
        run_id=run.run_id,
    )

    assert result["current_stage"] == "STRUCTURAL_ADJUDICATION"
    assert result["stages"][0]["kind"] == "PARTITIONED_PLAN"
    manifests = [
        json.loads(Path(path).read_text(encoding="utf-8"))
        for path in result["task_manifests"]
    ]
    assert [manifest["expected_references"] for manifest in manifests] == [
        ["MAT 1:1", "MAT 1:2", "MAT 1:3"],
        ["MAT 1:4", "MAT 1:5"],
    ]
    assert [manifest["parent_review_portion_id"] for manifest in manifests] == [
        "SAW-RTC-MAT-VRS-REPORT-ONLY-U001",
        "SAW-RTC-MAT-VRS-REPORT-ONLY-U002",
    ]
    act_text = (Path(result["task_manifests"][0]).parent / "ACT.md").read_text(
        encoding="utf-8"
    )
    assert "never block RTC or make a review portion indivisible" in act_text


def test_current_contract_surfaces_have_no_removed_workflow_vocabulary(package_root: Path) -> None:
    """Lint all current human/model contract surfaces, excluding history and retained source baselines."""
    files: list[Path] = [package_root / "README.md", package_root / "docs/OPERATOR-GUIDE.md"]
    for root_name in ("docs", "jobs", "workflows", "skills"):
        root = package_root / root_name
        for path in root.rglob("*"):
            if not path.is_file() or path.suffix.lower() not in {".md", ".yml", ".yaml"}:
                continue
            if "history" in path.parts or path.name.startswith("ORIGINAL-"):
                continue
            files.append(path)
    files.extend([package_root / "system/src/sage/natural_language.py", package_root / "system/src/sage/menu.py"])
    text = "\n".join(path.read_text(encoding="utf-8") for path in files).casefold()
    forbidden = (
        "sessions, pins",
        "review an existing `usbol` target",
        "saw rtc - review a bounded target",
        "deterministic preflight/direct findings",
        "generation pin",
    )
    for phrase in forbidden:
        assert phrase not in text, phrase


def test_grammar_date_is_true_iso_calendar_date(make_workspace) -> None:
    """Reject impossible dates even when they match YYYY-MM-DD text shape."""
    root = make_workspace(qualification_status="VALIDATED")
    path = root / "system/config/profiles/grammar/en/bol-target.yml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data["profile"]["last_reviewed"] = "2026-99-99"
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    with pytest.raises(ConfigurationError, match="valid ISO calendar date"):
        load_grammar_profile(path, expected_profile_id="bol-target", expected_language="en", expected_role="TARGET")


def test_project_role_schema_exactly_matches_runtime_canonical_set(package_root: Path) -> None:
    """Keep declarative project-role grammar byte-for-concept aligned with executable canonical vocabulary."""
    schema = yaml.safe_load((package_root / "system/config/schemas/project-scope.schema.yml").read_text(encoding="utf-8"))
    assert set(schema["roles"]["values"]) == PROJECT_ROLE_VALUES


def test_external_project_format_usj_is_rejected(make_workspace) -> None:
    """Keep USJ as an internal representation rather than an external Scripture resource format."""
    root = make_workspace(qualification_status="VALIDATED")
    settings = root / "ecosystem.yml"
    data = yaml.safe_load(settings.read_text(encoding="utf-8"))
    data["projects"]["idKKHv0"]["format"] = "USJ"
    settings.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    with pytest.raises(ConfigurationError, match="format"):
        load_ecosystem(settings)


def test_saw_finding_accepts_discontiguous_portion_reporting(tmp_path: Path) -> None:
    """One finding may cite multiple bounded portions without turning the citation into a book token."""
    payload = {
        "schema_version": "2.0",
        "task_id": "saw-rtc-amo-fixture",
        "operation": "rtc",
        "stage": "REFERENCE_TEXT_COMPARISON",
        "scope": "AMO 1:11-15",
        "focus": None,
        "check_type": None,
        "coverage": {
            "status": "COMPLETE",
            "reviewed_references": [
                "AMO 1:11",
                "AMO 1:12",
                "AMO 1:13",
                "AMO 1:14",
                "AMO 1:15",
            ],
        },
        "review_receipts": [{
            "receipt_id": "RR-AMO",
            "work_unit_id": "WU-AMO-1",
            "task_fingerprint": "fixture-fingerprint",
            "reviewed_references": [
                "AMO 1:11",
                "AMO 1:12",
                "AMO 1:13",
                "AMO 1:14",
                "AMO 1:15",
            ],
            "checks_performed": ["MEANING"],
            "evidence_summary": "Reviewed the complete Amos work unit.",
        }],
        "structural_adjudications": [],
        "ol_review_requests": [],
        "findings": [{
            "finding_id": "F001",
            "target_reference": "AMO 1:11; AMO 1:14",
            "category": "MEANING",
            "issue": "The same issue affects two non-contiguous portions.",
            "required_action": "Review both cited portions.",
            "action_level": "REVIEW",
            "confidence": "HIGH",
            "evidence_ids": ["REFERENCE", "WIP"],
            "grammar_rule_ids": [],
            "original_language_evidence": "",
        }],
    }
    path = tmp_path / "findings.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    result = validate_saw_findings(
        path,
        task_id="saw-rtc-amo-fixture",
        operation="rtc",
        rtc_stage="REFERENCE_TEXT_COMPARISON",
        scope_value="AMO 1:11-15",
        focus=None,
        check_type=None,
        expected_references=[
            "AMO 1:11",
            "AMO 1:12",
            "AMO 1:13",
            "AMO 1:14",
            "AMO 1:15",
        ],
        structural_candidate_ids=[],
        grammar_rule_ids=[],
        allowed_evidence_ids=["REFERENCE", "WIP"],
        task_fingerprint="fixture-fingerprint",
        required_review_checks=["MEANING"],
        expected_work_unit_ids=["WU-AMO-1"],
    )
    assert result["findings"][0]["target_reference"] == "AMO 1:11; AMO 1:14"


def test_saw_finding_discontiguous_portion_must_remain_inside_work_unit(tmp_path: Path) -> None:
    """Every portion in a multi-part finding citation remains bounded by the immutable task scope."""
    payload = {
        "schema_version": "2.0",
        "task_id": "saw-rtc-amo-fixture",
        "operation": "rtc",
        "stage": "REFERENCE_TEXT_COMPARISON",
        "scope": "AMO 1:11-15",
        "focus": None,
        "check_type": None,
        "coverage": {"status": "COMPLETE", "reviewed_references": ["AMO 1:11"]},
        "review_receipts": [{
            "receipt_id": "RR-AMO",
            "work_unit_id": "WU-AMO-1",
            "task_fingerprint": "fixture-fingerprint",
            "reviewed_references": ["AMO 1:11"],
            "checks_performed": ["MEANING"],
            "evidence_summary": "Reviewed the bounded coordinate.",
        }],
        "structural_adjudications": [],
        "ol_review_requests": [],
        "findings": [{
            "finding_id": "F001",
            "target_reference": "AMO 1:11; AMO 2:1",
            "category": "MEANING",
            "issue": "Fixture issue.",
            "required_action": "Review.",
            "action_level": "REVIEW",
            "confidence": "HIGH",
            "evidence_ids": ["REFERENCE", "WIP"],
            "grammar_rule_ids": [],
            "original_language_evidence": "",
        }],
    }
    path = tmp_path / "findings.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    result = validate_saw_findings(
        path,
        task_id="saw-rtc-amo-fixture",
        operation="rtc",
        rtc_stage="REFERENCE_TEXT_COMPARISON",
        scope_value="AMO 1:11-15",
        focus=None,
        check_type=None,
        expected_references=["AMO 1:11"],
        structural_candidate_ids=[],
        grammar_rule_ids=[],
        allowed_evidence_ids=["REFERENCE", "WIP"],
        task_fingerprint="fixture-fingerprint",
        required_review_checks=["MEANING"],
        expected_work_unit_ids=["WU-AMO-1"],
    )
    # The out-of-scope finding is dropped and recorded; the unit itself is still accepted.
    assert result["findings"] == []
    assert "outside the bounded task scope" in result["salvage_records"][0]["message"]


def test_meaning_stage_strips_stale_original_language_filler(package_root: Path, make_workspace) -> None:
    """A non-OL RTC stage drops legacy 'not consulted/prohibited' OL text and records the correction."""
    root = make_workspace(qualification_status="VALIDATED", verse_max=2)
    _initialize(package_root, root)
    config = load_ecosystem(root / "ecosystem.yml")
    plan = create_act_task(
        config, workflow="saw", operation="rtc", output_project_id="usWIP",
        contemporary_source_id="usNIVv2", scope_value="MAT 1:1-2",
    )
    manifest_path = Path(plan["manifest_path"])
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    document = _meaning_document(manifest)
    document["findings"] = [{
        "finding_id": "F-STALE-OL",
        "target_reference": "MAT 1:1",
        "category": "MEANING",
        "issue": "Fixture issue.",
        "required_action": "Review.",
        "action_level": "REVIEW",
        "confidence": "MEDIUM",
        "evidence_ids": [manifest["allowed_evidence_ids"][0]],
        "grammar_rule_ids": [],
        "original_language_evidence": "Not consulted, as prohibited for this stage.",
    }]
    (manifest_path.parent / "output" / "findings.json").write_text(json.dumps(document), encoding="utf-8")
    submit_with_receipt(config, manifest_path)
    normalized = json.loads((manifest_path.parent / "validation" / "normalized-findings.json").read_text(encoding="utf-8"))
    assert normalized["findings"][0]["original_language_evidence"] == ""
    records = exceptions_for_run(manifest_path.parents[2])
    assert [(row["code"], row["effect"]) for row in records] == [("SAW_FINDING_CORRECTED", "CORRECTED")]


def test_scoped_predecessor_projection_drops_unrelated_large_chapter_payload() -> None:
    """Partition children inherit only predecessor evidence intersecting their Scripture scope."""
    from sage.act_tasks import _scope_project_predecessor
    from sage.references import parse_scope

    unrelated = "X" * 240_000
    document = {
        "scope": "DAN",
        "coverage": {"status": "COMPLETE", "reviewed_references": ["DAN 1:1", "DAN 2:1"]},
        "review_receipts": [
            {"receipt_id": "R1", "reviewed_references": ["DAN 1:1"]},
            {"receipt_id": "R2", "reviewed_references": ["DAN 2:1"]},
        ],
        "findings": [
            {"finding_id": "F1", "target_reference": "DAN 1:1", "issue": "chapter one"},
            {"finding_id": "F2", "target_reference": "DAN 2:1", "issue": unrelated},
        ],
        "ol_review_requests": [
            {"request_id": "OL1", "target_reference": "DAN 1:1"},
            {"request_id": "OL2", "target_reference": "DAN 2:1", "question": unrelated},
        ],
        "ol_resolutions": [],
        "work_units": [{"scope": "DAN 1:1"}, {"scope": "DAN 2:1"}],
    }
    scoped = _scope_project_predecessor(document, parse_scope("DAN 1"))
    serialized = json.dumps(scoped)
    assert unrelated not in serialized
    assert scoped["coverage"]["reviewed_references"] == ["DAN 1:1"]
    assert [row["finding_id"] for row in scoped["findings"]] == ["F1"]
    assert [row["request_id"] for row in scoped["ol_review_requests"]] == ["OL1"]
    assert [row["scope"] for row in scoped["work_units"]] == ["DAN 1:1"]


def _vrs_workspace(package_root: Path, make_workspace, mapping: str, *, blank_reference_verse: int | None = None):
    """Build a MAT 1:1-3 workspace with one WIP VRS mapping and optionally one empty REFERENCE verse."""
    root = make_workspace(qualification_status="VALIDATED", verse_max=3)
    (storage_layout(root).projects_root / "usWIP/custom.vrs").write_text(mapping, encoding="utf-8")
    if blank_reference_verse is not None:
        reference_text = storage_layout(root).projects_root / "usNIVv2/41MAT.SFM"
        reference_text.write_text(
            "\n".join(
                f"\\v {blank_reference_verse}" if line.startswith(f"\\v {blank_reference_verse} ") else line
                for line in reference_text.read_text(encoding="utf-8").splitlines()
            )
            + "\n",
            encoding="utf-8",
        )
    settings = root / "ecosystem.yml"
    settings_data = yaml.safe_load(settings.read_text(encoding="utf-8"))
    settings_data["projects"]["usWIP"]["versification"]["custom_file"] = "custom.vrs"
    settings.write_text(yaml.safe_dump(settings_data, sort_keys=False), encoding="utf-8")
    _initialize(package_root, root)
    return load_ecosystem(root / "ecosystem.yml")


def test_vrs_merge_with_text_on_both_sides_is_decided_without_the_model(package_root: Path, make_workspace) -> None:
    """A WIP merge whose WIP and REFERENCE both carry text is no finding and needs no structural stage."""
    config = _vrs_workspace(package_root, make_workspace, "#! &MAT 1:2-3 = MAT 1:2\n")
    plan = create_act_task(
        config, workflow="saw", operation="rtc", output_project_id="usWIP",
        contemporary_source_id="usNIVv2", scope_value="MAT 1:1-3",
    )
    assert plan["current_stage"] == "REFERENCE_TEXT_COMPARISON"
    composite = json.loads(Path(plan["plan_path"]).read_text(encoding="utf-8"))
    assert composite["structural_stage_required"] is False
    assert [row["outcome"] for row in composite["structural_resolutions"]] == ["NO_FINDING"]
    assert composite["deterministic_findings"] == []


def test_vrs_shift_with_missing_reference_text_is_a_deterministic_finding(package_root: Path, make_workspace) -> None:
    """A coordinate shift whose REFERENCE verse is empty becomes a STRUCTURE finding without a model call."""
    config = _vrs_workspace(package_root, make_workspace, "MAT 1:3 = MAT 1:2\n", blank_reference_verse=2)
    plan = create_act_task(
        config, workflow="saw", operation="rtc", output_project_id="usWIP",
        contemporary_source_id="usNIVv2", scope_value="MAT 1:1-3",
    )
    composite = json.loads(Path(plan["plan_path"]).read_text(encoding="utf-8"))
    [finding] = composite["deterministic_findings"]
    assert finding["category"] == "STRUCTURE"
    assert finding["target_reference"] == "MAT 1:3"
    assert "none in usNIVv2" in finding["issue"]
    assert plan["current_stage"] == "REFERENCE_TEXT_COMPARISON"
