"""Shared exception reports: content problems become reported exceptions, only integrity guards stop a Run.

One structured record, one integrity-code list, one retry-then-NOT_ASSESSED policy, and one report
section serve BIC, RTC, STC, and NCA. This module sits on top of ``execution_events``.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from .atomic import atomic_write_json
from .coverage import assess_coverage
from .execution_events import (
    _BINDING_CODES,
    _COMMIT_CODES,
    _FINALIZATION_CODES,
    _STALE_CODES,
    _scrub,
    load_events,
    utc_now,
)
from .human_output import catalogue_text
from .stop_catalog import stop_entry
from .state import append_event

NOT_ASSESSED = "NOT_ASSESSED"
# Failed attempts allowed per work unit before its coordinates are reported as not assessed.
MAX_UNIT_ATTEMPTS = 3
EXCEPTION_REPORT_FILE = "EXCEPTION-REPORTS.jsonl"
NOT_ASSESSED_RESULT_FILE = "not-assessed.json"
SEVERITIES = ("INFORMATION", "WARNING", "ERROR")
EFFECTS = ("RETRY", NOT_ASSESSED, "FLAGGED", "CORRECTED", "STOP")

# Detected data-integrity breaches in a sealed NCA task: a soft, resumable framing would misrepresent them.
NCA_INTEGRITY_FAILURE_CODES = frozenset(
    {
        "LLM_TASK_OUTPUT_NOT_EMPTY",
        "NCA_PHASE_CHECKPOINT_INVALID",
        "EXECUTION_RECEIPT_OUTPUT_MISMATCH",
    }
)
# Path safety, sealed task identity, pinned contracts, and routing guards.
_PATH_AND_CONTRACT_CODES = frozenset(
    {
        "EXTERNAL_PATH_ESCAPE",
        "LLM_TASK_PATH_INVALID",
        "LLM_TASK_READ_INVALID",
        "LLM_TASK_GOVERNANCE_INPUT_INVALID",
        "LLM_TASK_EVIDENCE_POLICY_INVALID",
        "LLM_TASK_SKILL_IDENTITY_INVALID",
        "LLM_TASK_INVALID",
        "LLM_TASK_NOT_FOUND",
        "TASK_ROUTE_BYPASS_PROHIBITED",
        "BIC_PROTECTED_CONTRACT_MISSING",
        "BIC_PROTECTED_CONTRACT_STALE",
        "BIC_PROTECTED_CONTRACT_HASH_MISMATCH",
        "RESULT_COVERAGE_DRIFT",
        "DUPLICATE_WORK_UNIT_RESULT",
        "MISSING_WORK_UNIT_RESULT",
        "RTC_TASK_CONTRACT_INVALID",
        "STC_TASK_CONTRACT_INVALID",
        "STC_OL_AUTHORITY_MISMATCH",
        "LLM_RESPONSE_ROUTE_MISMATCH",
        "TASK_SUBMISSION_TAMPERED",
        "EXECUTION_RECEIPT_MISSING",
        "LLM_ANALYSIS_WORK_UNIT_LAYOUT_INVALID",
        "LLM_SAW_WORK_UNIT_LAYOUT_INVALID",
    }
)
INTEGRITY_CODES = frozenset(
    {
        *NCA_INTEGRITY_FAILURE_CODES,
        *_STALE_CODES,
        *_BINDING_CODES,
        *_COMMIT_CODES,
        *_FINALIZATION_CODES,
        *_PATH_AND_CONTRACT_CODES,
    }
)
_INTEGRITY_FRAGMENTS = ("STALE", "FINGERPRINT_MISMATCH", "BINDING_MISMATCH", "HASH_MISMATCH", "PATH_ESCAPE")
# Environment conditions (login, provider outage) say nothing about content, so they pause the Run.
_ENVIRONMENT_DISPOSITIONS = frozenset({"INPUT_REQUIRED", "TASK_PAUSED"})
# Provider, configuration, and controller failures: retrying them only seals good work NOT_ASSESSED.
RUN_STOP_CODES = frozenset(
    {
        "CODEX_EXECUTION_NOT_READY",
        "PROVIDER_EXECUTION_NOT_READY",
        "MENU_CONTROLLER_COMMAND_FAILED",
        "CONFIGURATION_ERROR",
        "PROVIDER_ROUTE_UNAVAILABLE",
        "PROVIDER_ROUTE_IDENTITY_MISMATCH",
    }
)
# Base error-class codes say nothing specific; until each raise has its own code they keep the interim rule.
GENERIC_CODES = frozenset(
    {
        "SAGE_ERROR",
        "VALIDATION_ERROR",
        "CONFIGURATION_ERROR",
        "VERSIFICATION_ERROR",
        "TRANSACTION_ERROR",
        "GENERATION_ERROR",
        "MEMORY_GOVERNANCE_ERROR",
    }
)
# Proceed families whose repair is to run the unit again: retried before the Operator is asked.
_RETRIED_FAMILIES = frozenset({"P3", "P5"})
# A non-content code that already cost this many units is systemic: the next one stops the Run.
CIRCUIT_BREAKER_UNITS = 2


def is_integrity_code(code: str) -> bool:
    """Return whether one error code is an integrity guard that must stop a Run."""
    value = str(code or "").strip().upper()
    return value in INTEGRITY_CODES or any(fragment in value for fragment in _INTEGRITY_FRAGMENTS)


@dataclass(frozen=True)
class ExceptionRecord:
    """One reported exception: what was not assessed or corrected, where, why, and with what effect."""

    tool: str
    code: str
    message: str
    effect: str
    run_id: str | None = None
    job_id: str | None = None
    task_id: str | None = None
    work_unit: str | None = None
    stage: str | None = None
    coordinates: tuple[str, ...] = ()
    severity: str = "WARNING"
    attempts: int = 0
    evidence_path: str | None = None
    recorded_utc: str = field(default_factory=utc_now)

    def __post_init__(self) -> None:
        """Reject uncontrolled severity and effect values."""
        if self.severity not in SEVERITIES:
            raise ValueError(f"Unsupported exception severity: {self.severity}")
        if self.effect not in EFFECTS:
            raise ValueError(f"Unsupported exception effect: {self.effect}")

    def to_dict(self) -> dict[str, Any]:
        """Return the scrubbed JSON form persisted and rendered everywhere."""
        row = asdict(self)
        row["coordinates"] = list(self.coordinates)
        row["message"] = _scrub(self.message)
        return row


def unit_failure_action(
    code: str,
    disposition: str,
    attempts: int,
    *,
    cap: int = MAX_UNIT_ATTEMPTS,
    prior_not_assessed_codes: Sequence[str] = (),
) -> str:
    """Decide what the plan runner does after one failed work-unit attempt.

    ``attempts`` counts failures so far, including this one. The Run stop catalog decides: an external
    code (class b) STOPs; a source-text code (class a) is NOT_ASSESSED at once; a model-output code
    (class a, ``retry``) RETRYs until ``cap`` failures, then is NOT_ASSESSED. A class (c) code in the
    catalog STOPs so the Operator chooses Proceed with "[issue]" or Terminate Run; Redo (P3) and
    auto-repair (P5) codes are first retried until ``cap`` failures, since retrying is what Redo does
    (unless the code is an integrity guard, whose artifact a plain retry would meet again). Setup-only
    codes (class n) STOP. Generic codes (``VALIDATION_ERROR`` and the other base error codes) and codes
    missing from the catalog keep the interim rule until their raises get their own codes: integrity
    codes, environment conditions and provider/configuration/controller failures STOP; anything else
    RETRYs until ``cap`` failures, then the unit is NOT_ASSESSED. ``prior_not_assessed_codes`` are the
    codes of units this Run already sealed NOT_ASSESSED: a non-content code that recurs that often trips
    the circuit breaker and STOPs.
    """
    value = str(code or "").strip().upper()
    entry = stop_entry(value)
    if entry.known and entry.is_external:
        return "STOP"  # class (b): the Run stops and stays resumable; nothing is sealed NOT_ASSESSED
    if entry.known and entry.is_source:
        if not entry.retry:
            return NOT_ASSESSED  # source text: deterministic, so reported at once, never retried
        return "RETRY" if attempts < cap else NOT_ASSESSED  # model output: retry, then report
    if entry.known and value not in GENERIC_CODES:
        retried = entry.stop_class == "c" and entry.proceed in _RETRIED_FAMILIES and not is_integrity_code(value)
        if retried and attempts < cap:
            return "RETRY"
        return "STOP"  # class (c): the Operator decides; class (n): setup, nothing to retry
    if is_integrity_code(value) or value in RUN_STOP_CODES:
        return "STOP"
    if str(disposition or "").upper() in _ENVIRONMENT_DISPOSITIONS:
        return "STOP"
    content = str(disposition or "").upper() == "TASK_OUTPUT_REJECTED"
    if not content and sum(1 for item in prior_not_assessed_codes if str(item).upper() == value) >= CIRCUIT_BREAKER_UNITS:
        return "STOP"
    return "RETRY" if attempts < cap else NOT_ASSESSED


def _report_path(run_root: Path) -> Path:
    """Return the Run's append-only exception-report file."""
    return run_root / "diagnostics" / EXCEPTION_REPORT_FILE


def record_exception(run_root: Path, record: ExceptionRecord) -> dict[str, Any]:
    """Append one exception record to its Run's diagnostics and return its persisted form."""
    row = record.to_dict()
    append_event(_report_path(run_root), row)
    return row


def exceptions_for_run(run_root: Path) -> list[dict[str, Any]]:
    """Return every exception recorded for one Run, oldest first."""
    return load_events(_report_path(run_root))


def failed_attempts(run_root: Path, task_id: str) -> int:
    """Count the failed attempts already recorded for one task."""
    return sum(
        1
        for row in exceptions_for_run(run_root)
        if row.get("task_id") == task_id and row.get("effect") in {"RETRY", NOT_ASSESSED}
    )


def write_not_assessed_result(manifest_path: Path, record: ExceptionRecord) -> dict[str, Any]:
    """Seal one work unit as terminal NOT_ASSESSED so plan continuation and aggregation can proceed."""
    validation_root = manifest_path.parent / "validation"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    evidence = {
        "schema_version": "1.0",
        "status": NOT_ASSESSED,
        "task_id": manifest.get("task_id"),
        "operation": manifest.get("operation"),
        "scope": manifest.get("scope"),
        "expected_references": list(manifest.get("expected_references") or []),
        "exception": record.to_dict(),
    }
    atomic_write_json(validation_root / NOT_ASSESSED_RESULT_FILE, evidence)
    submission = {
        "schema_version": "1.0",
        "status": NOT_ASSESSED,
        "task_id": manifest.get("task_id"),
        "operation": manifest.get("operation"),
        "scope": manifest.get("scope"),
        "reason_code": record.code,
        "not_assessed_path": f"validation/{NOT_ASSESSED_RESULT_FILE}",
    }
    atomic_write_json(validation_root / "submission.json", submission)
    return evidence


def load_not_assessed_result(manifest_path: Path) -> dict[str, Any]:
    """Load the evidence of a NOT_ASSESSED work unit."""
    path = manifest_path.parent / "validation" / NOT_ASSESSED_RESULT_FILE
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"NOT_ASSESSED evidence is missing or invalid: {path}") from exc
    if not isinstance(value, dict):
        raise ValueError(f"NOT_ASSESSED evidence must be an object: {path}")
    return value


def coverage_document(
    reviewed: Sequence[str],
    not_assessed: Sequence[str],
    *,
    findings_present: bool,
    restrictions: Iterable[str] = (),
) -> dict[str, Any]:
    """Derive one coverage record through ``assess_coverage``; extras appear only when something was not assessed."""
    reviewed_list = list(reviewed)
    missing = list(not_assessed)
    assessment = assess_coverage(
        findings_present=findings_present,
        required_evidence_complete=not missing,
        restrictions=restrictions,
        assessed=bool(reviewed_list) or not missing,
    )
    document: dict[str, Any] = {"status": assessment.coverage, "reviewed_references": reviewed_list}
    if missing:
        document.update(
            {
                "result": assessment.result,
                "confidence_basis": assessment.confidence_basis,
                "not_assessed_references": missing,
                "restrictions": list(assessment.restrictions),
            }
        )
    return document


def write_run_exception_report(run_root: Path, *, language: str = "en") -> Path | None:
    """Write the Run's standalone "Exceptions — not assessed" report; None when nothing was lost."""
    section = render_exceptions_section(exceptions_for_run(run_root), language=language)
    if not section:
        return None
    path = run_root / "diagnostics" / "EXCEPTIONS-NOT-ASSESSED.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(["# SAGE Exception Report", "", *section]).rstrip() + "\n", encoding="utf-8")
    return path


def not_assessed_rows(records: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Keep the records whose effect is that coordinates were not assessed."""
    return [dict(row) for row in records if row.get("effect") == NOT_ASSESSED]


def render_exceptions_section(records: Iterable[Mapping[str, Any]], *, language: str = "en") -> list[str]:
    """Render the shared "Exceptions — not assessed" section and any automatic repairs, or nothing."""
    records = [dict(row) for row in records]
    rows = not_assessed_rows(records)
    lines: list[str] = []
    if rows:
        lines.extend([
            f"## {catalogue_text(language, 'report.exceptions_not_assessed')}",
            "",
            catalogue_text(language, "report.exceptions_not_assessed_note"),
            "",
        ])
    for row in rows:
        coordinates = ", ".join(str(value) for value in row.get("coordinates") or []) or str(row.get("work_unit") or "")
        lines.extend(
            [
                f"### {coordinates or row.get('code', '')}",
                "",
                f"- Code: `{row.get('code', '')}`; attempts: `{row.get('attempts', 0)}`; severity: `{row.get('severity', '')}`",
                f"- Stage: `{row.get('stage') or ''}`; work unit: `{row.get('work_unit') or ''}`",
                f"- {row.get('message', '')}",
            ]
        )
        if row.get("evidence_path"):
            lines.append(f"- Evidence: `{row['evidence_path']}`")
        lines.append("")
    repairs = [row for row in records if row.get("effect") == "CORRECTED"]
    if repairs:
        # Run stop policy P5: result-neutral repairs run without asking and are noted here (PO Q2).
        lines.extend([
            f"## {catalogue_text(language, 'report.automatic_repairs')}",
            "",
            catalogue_text(language, "report.automatic_repairs_note"),
            "",
        ])
        lines.extend(f"- `{row.get('code', '')}`: {row.get('message', '')}" for row in repairs)
        lines.append("")
    return lines


def record_repair(
    run_root: Path, *, tool: str, code: str, message: str, run_id: str | None = None, job_id: str | None = None,
    stage: str | None = None, once: bool = True,
) -> dict[str, Any] | None:
    """Record one repair (effect ``CORRECTED``); automatic ones once per Run and code (None when already noted).

    An Operator-chosen redo passes ``once=False``: each redo is its own entry.
    """
    if once and any(row.get("effect") == "CORRECTED" and row.get("code") == code for row in exceptions_for_run(run_root)):
        return None
    return record_exception(run_root, ExceptionRecord(
        tool=tool, code=code, message=message, effect="CORRECTED", run_id=run_id, job_id=job_id, stage=stage,
        severity="INFORMATION",
    ))


def apply_unit_failure(
    run_root: Path,
    manifest_path: Path,
    *,
    tool: str,
    code: str,
    message: str,
    disposition: str,
    run_id: str | None = None,
    job_id: str | None = None,
    work_unit: str | None = None,
    stage: str | None = None,
    evidence_path: str | None = None,
) -> tuple[str, int]:
    """Apply the one work-unit failure policy shared by the menu and the CLI.

    Records the failed attempt and seals the unit NOT_ASSESSED once the cap is reached; returns the action
    (``STOP``, ``RETRY``, or ``NOT_ASSESSED``) and the attempt number. ``STOP`` records nothing, so the Run
    stays resumable exactly where it stopped.
    """
    from .references import atomic_reference_labels

    manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    task_id = str(manifest.get("task_id") or "")
    attempts = failed_attempts(run_root, task_id) + 1
    action = unit_failure_action(
        code,
        disposition,
        attempts,
        prior_not_assessed_codes=[str(row.get("code") or "") for row in not_assessed_rows(exceptions_for_run(run_root))],
    )
    if action == "STOP":
        return action, attempts
    record = ExceptionRecord(
        tool=tool,
        code=code,
        message=message,
        effect="RETRY" if action == "RETRY" else NOT_ASSESSED,
        run_id=run_id,
        job_id=job_id,
        task_id=task_id,
        work_unit=work_unit,
        stage=stage,
        coordinates=tuple(atomic_reference_labels(str(value) for value in manifest.get("expected_references") or [])),
        attempts=attempts,
        evidence_path=evidence_path,
    )
    record_exception(run_root, record)
    if action == NOT_ASSESSED:
        write_not_assessed_result(Path(manifest_path), record)
    return action, attempts


# ---------- Operator decisions at a Run stop (TODO-20261203-001 step 4) ----------

ROUTE_CONSENT_FILE = "UNQUALIFIED-ROUTE-ACCEPTED.json"


def route_consent(run_root: Path) -> dict[str, Any] | None:
    """Return the Operator's P4 decision to run this Run on an unqualified route, or None."""
    path = run_root / "diagnostics" / ROUTE_CONSENT_FILE
    if not path.is_file():
        return None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None  # an unreadable consent is no consent: the next unit asks again
    return dict(value) if isinstance(value, dict) else None


def record_route_consent(
    run_root: Path, *, tool: str, code: str, message: str, run_id: str | None = None, job_id: str | None = None,
) -> dict[str, Any]:
    """Record Proceed on an unqualified route (P4, PO 2026-12-04): it holds for the rest of this Run only.

    Every later unit of the Run runs on the provisional route; its receipt names the route and its
    qualification PROVISIONAL_UNQUALIFIED, and the Run's report says the Operator chose it.
    """
    existing = route_consent(run_root)
    if existing is not None:
        return existing
    value = {
        "schema_version": "1.0",
        "code": str(code or "SAGE_ERROR").strip().upper(),
        "message": _scrub(str(message)),
        "decided_by": "OPERATOR",
        "accepted_utc": utc_now(),
    }
    atomic_write_json(run_root / "diagnostics" / ROUTE_CONSENT_FILE, value)
    record_repair(
        run_root,
        tool=tool,
        code=value["code"],
        message=(
            f'Operator chose Proceed with "{value["code"]}": {value["message"]} From here on this Run uses the '
            + ("global override route" if value["code"] == "GLOBAL_OVERRIDE_NOT_QUALIFIED_FOR_SKILL" else "provisional route")
            + ", which is not qualified for this task; every unit it ran is labeled "
            "PROVISIONAL_UNQUALIFIED in its receipt."
        ),
        run_id=run_id,
        job_id=job_id,
    )
    return value


TERMINATION_FILE = "RUN-TERMINATED.json"
TERMINATED_STATUS = "TERMINATED"


def _termination_path(run_root: Path) -> Path:
    """Return the Run's termination marker."""
    return run_root / "diagnostics" / TERMINATION_FILE


def termination_record(run_root: Path) -> dict[str, Any] | None:
    """Return the Run's termination decision, or None while the Run may still continue."""
    path = _termination_path(run_root)
    if not path.is_file():
        return None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"code": "UNKNOWN", "message": "The termination record could not be read.", "decided_by": "UNKNOWN"}
    return dict(value) if isinstance(value, dict) else None


def mark_terminated(
    run_root: Path,
    *,
    tool: str,
    code: str,
    message: str,
    decided_by: str,
    run_id: str | None = None,
    job_id: str | None = None,
) -> dict[str, Any]:
    """Record that this Run ends here: no further unit is run, the remaining units are reported NOT_ASSESSED.

    ``decided_by`` is ``OPERATOR`` (the Operator chose Terminate Run) or ``NO_OPERATOR`` (nobody was
    present to answer, so SAGE terminated rather than Proceed on the Operator's behalf).
    """
    existing = termination_record(run_root)
    if existing is not None:
        return existing
    value = {
        "schema_version": "1.0",
        "code": str(code or "SAGE_ERROR").strip().upper(),
        "message": _scrub(str(message)),
        "decided_by": decided_by,
        "terminated_utc": utc_now(),
    }
    if decided_by == "NO_OPERATOR":
        value["open_question"] = f'Proceed with "{value["code"]}" or Terminate Run'
    atomic_write_json(_termination_path(run_root), value)
    record_exception(
        run_root,
        ExceptionRecord(
            tool=tool,
            code=value["code"],
            message=(
                f"Run terminated at this issue ({'Operator decision' if decided_by == 'OPERATOR' else 'no Operator present to answer'}): "
                f"{value['message']}"
            ),
            effect="STOP",
            run_id=run_id,
            job_id=job_id,
            severity="ERROR",
        ),
    )
    return value


def seal_unit_not_assessed(
    run_root: Path,
    manifest_path: Path,
    *,
    tool: str,
    code: str,
    message: str,
    run_id: str | None = None,
    job_id: str | None = None,
    work_unit: str | None = None,
    stage: str | None = None,
) -> dict[str, Any]:
    """Report one unit NOT_ASSESSED for a stated cause without running it (Terminate, or Proceed P2)."""
    from .references import atomic_reference_labels

    manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    record = ExceptionRecord(
        tool=tool,
        code=str(code or "SAGE_ERROR").strip().upper(),
        message=message,
        effect=NOT_ASSESSED,
        run_id=run_id,
        job_id=job_id,
        task_id=str(manifest.get("task_id") or "") or None,
        work_unit=work_unit,
        stage=stage,
        coordinates=tuple(atomic_reference_labels(str(value) for value in manifest.get("expected_references") or [])),
        attempts=failed_attempts(run_root, str(manifest.get("task_id") or "")),
    )
    row = record_exception(run_root, record)
    write_not_assessed_result(Path(manifest_path), record)
    return row
