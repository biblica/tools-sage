"""The Run stop catalog: one class, Proceed family and next step per stop code (TODO-20261203-001 step 2)."""

from __future__ import annotations

import csv
import re
from pathlib import Path

import pytest

from sage import exception_reports, execution_events
from sage.errors import ValidationError
from sage.exception_reports import NOT_ASSESSED, unit_failure_action
from sage.execution_events import classify_exception, record_exception_event
from sage.stop_catalog import FAMILIES, catalog_codes, load_catalog, stop_entry

ROOT = Path(__file__).resolve().parents[1]
INVENTORY = ROOT / "config/project-management/reviews/data/run-stops-20261203.tsv"


def test_catalog_validates_and_defines_every_proceed_family() -> None:
    """Every entry has a controlled class, family and who-fixes value."""
    document = load_catalog()
    assert set(document["families"]) == set(FAMILIES)
    assert len(document["codes"]) > 250


def test_every_inventoried_code_is_in_the_catalog() -> None:
    """The 2026-12-03 inventory and the catalog name the same stop codes."""
    pattern = re.compile(r"\b[A-Z][A-Z0-9]+(?:_[A-Z0-9]+)+\b")
    with INVENTORY.open(encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle, delimiter="\t"))
    inventoried = {
        code
        for row in rows
        for code in pattern.findall(re.sub(r"\([^)]*\)", "", row["code"]))
    } - {"READY_TO_EXECUTE", "NOT_ASSESSED"}
    assert sorted(inventoried - catalog_codes()) == []


def test_every_code_in_the_shared_stop_sets_is_in_the_catalog() -> None:
    """No hard-coded stop, provider or output code is missing from the catalog."""
    sets = [
        execution_events._PROVIDER_INPUT_CODES,
        execution_events._PROVIDER_PAUSE_CODES,
        execution_events._STALE_CODES,
        execution_events._FINALIZATION_CODES,
        execution_events._COMMIT_CODES,
        execution_events._COMMIT_PREFLIGHT_CODES,
        execution_events._BINDING_CODES,
        execution_events._OUTPUT_CODES,
        execution_events.PROVIDER_UNAVAILABLE_CODES,
        exception_reports.INTEGRITY_CODES,
        exception_reports.RUN_STOP_CODES,
    ]
    # Legacy SAW_ codes resolve through stop_entry to their RTC_/STC_ entries.
    missing = sorted(code for values in sets for code in values if not stop_entry(code).known)
    assert missing == []


def test_catalog_classes_agree_with_the_shared_classification() -> None:
    """Provider codes are external; integrity guards are never source problems; output codes retry."""
    for code in execution_events._PROVIDER_INPUT_CODES | execution_events._PROVIDER_PAUSE_CODES:
        assert stop_entry(code).stop_class == "b", code
    for code in exception_reports.INTEGRITY_CODES:
        assert stop_entry(code).stop_class in {"c", "n"}, code
    for code in execution_events._OUTPUT_CODES:
        entry = stop_entry(code)
        assert entry.stop_class == "a" and entry.retry, code


def test_po_answers_are_reflected() -> None:
    """Q3 route changes, Q5 split and Q6 over-budget units carry the decided class and family."""
    assert (stop_entry("NCA_MODEL_ROUTE_CHANGED").stop_class, stop_entry("NCA_MODEL_ROUTE_CHANGED").proceed) == ("c", "P4")
    assert stop_entry("PROVIDER_ROUTE_UNAVAILABLE").stop_class == "b"
    assert (stop_entry("PROVIDER_ROUTE_IDENTITY_MISMATCH").stop_class, stop_entry("PROVIDER_ROUTE_IDENTITY_MISMATCH").proceed) == ("c", "P4")
    assert (stop_entry("LLM_HANDOFF_CONTEXT_LIMIT_EXCEEDED").stop_class, stop_entry("LLM_HANDOFF_CONTEXT_LIMIT_EXCEEDED").proceed) == ("c", "P2")
    for code in ("EXTERNAL_PATH_ESCAPE", "LOCK_ERROR", "INCOMPLETE_TRANSACTION", "BIC_PROTECTED_CONTRACT_HASH_MISMATCH"):
        assert stop_entry(code).proceed == "P7" and not stop_entry(code).safe_proceed, code


def test_unknown_and_legacy_codes() -> None:
    """An unlisted in the catalog code defaults to class c with no safe Proceed; SAW_ codes resolve to RTC_/STC_."""
    unknown = stop_entry("SOMETHING_NEW_HAPPENED")
    assert not unknown.known and unknown.stop_class == "c" and unknown.proceed == "P7"
    legacy = stop_entry("SAW_APPROVED_PLAN_STALE")
    assert legacy.known and legacy.proceed == stop_entry("RTC_APPROVED_PLAN_STALE").proceed


@pytest.mark.parametrize(
    ("code", "first", "at_cap"),
    [
        ("TARGET_SCOPE_COMPLEX_VERSE_UNSUPPORTED", NOT_ASSESSED, NOT_ASSESSED),  # source text: report at once
        ("STC_WIP_MISSING", NOT_ASSESSED, NOT_ASSESSED),
        ("BIC_OUTPUT_INVALID", "RETRY", NOT_ASSESSED),  # model output: retry, then report
        ("LLM_PROVIDER_RATE_LIMITED", "STOP", "STOP"),  # external
        ("SECONDARY_REPORT_ROUTE_UNAVAILABLE", "RETRY", NOT_ASSESSED),  # assistive output, unchanged
    ],
)
def test_unit_failure_action_follows_the_catalog(code: str, first: str, at_cap: str) -> None:
    """Classes a and b decide the unit action; source problems are no longer retried for nothing (RS-11)."""
    disposition = classify_exception(ValidationError("x", code=code))[0]
    assert unit_failure_action(code, disposition, 1) == first
    assert unit_failure_action(code, disposition, 3) == at_cap


@pytest.mark.parametrize(
    ("code", "first", "at_cap"),
    [
        ("ACT_INPUT_STALE", "STOP", "STOP"),  # P1: the Operator decides
        ("LOCK_ERROR", "STOP", "STOP"),  # P7: no longer retried three times for nothing (RS-11)
        ("LLM_HANDOFF_CONTEXT_LIMIT_EXCEEDED", "STOP", "STOP"),  # P2, PO Q6
        ("EXECUTION_RECEIPT_IDENTITY_MISMATCH", "RETRY", "STOP"),  # P3: redo by retrying, then ask
        ("LLM_TASK_OUTPUT_NOT_EMPTY", "STOP", "STOP"),  # P3 integrity guard
        ("WORKSPACE_INITIALIZATION_BLOCKED", "RETRY", "STOP"),  # P5: auto-repair by retrying, then ask
        ("NCA_PHASE_CHECKPOINT_INVALID", "STOP", "STOP"),  # P3 but an integrity guard: no blind retry
        ("SQS_CONFIG_INVALID", "STOP", "STOP"),  # class n
    ],
)
def test_class_c_codes_go_to_the_operator(code: str, first: str, at_cap: str) -> None:
    """A listed in the catalog class-(c) code stops for the Operator prompt; Redo and auto-repair codes retry first."""
    disposition = classify_exception(ValidationError("x", code=code))[0]
    assert unit_failure_action(code, disposition, 1) == first
    assert unit_failure_action(code, disposition, 3) == at_cap


def test_generic_codes_keep_the_interim_rule() -> None:
    """Base error codes still retry to NOT_ASSESSED until their raises get their own codes."""
    assert unit_failure_action("VALIDATION_ERROR", "ERROR", 1) == "RETRY"
    assert unit_failure_action("VALIDATION_ERROR", "ERROR", 3) == NOT_ASSESSED
    assert unit_failure_action("CONFIGURATION_ERROR", "ERROR", 1) == "STOP"


def test_recorded_event_carries_the_stop_entry_and_a_next_action(tmp_path: Path) -> None:
    """RS-14: an event names its class and who fixes it, and gets a next action when the raise has none."""
    run_root = tmp_path / "run"
    event = record_exception_event(
        tmp_path, ValidationError("Sealed input changed", code="ACT_INPUT_STALE"), run_root=run_root
    )
    assert event["stop"] == {"class": "c", "proceed": "P1", "who_fixes": "OPERATOR", "known": True}
    assert "Restart active Run" in event["next_action"]
    report = Path(event["report_path"]).read_text(encoding="utf-8")
    assert "- Stop class: `c`, Proceed P1; fixed by operator" in report

    own = record_exception_event(
        tmp_path,
        ValidationError("x", code="ACT_INPUT_STALE", next_action="Do the specific thing."),
        run_root=run_root,
    )
    assert own["next_action"] == "Do the specific thing."
