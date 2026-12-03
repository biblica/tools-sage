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


@pytest.mark.parametrize(
    ("code", "first", "at_cap"),
    [
        ("ACT_TASK_STATE_INVALID", "STOP", "STOP"),  # was VALIDATION_ERROR: three blind retries, then NOT_ASSESSED
        ("ACT_INPUT_MISSING", "STOP", "STOP"),  # P1, like LLM_TASK_READ_MISSING
        ("BIC_INSPECT_ALREADY_COMMITTED", "STOP", "STOP"),  # was MEMORY_GOVERNANCE_ERROR
        ("SKILL_REGISTRY_INVALID", "STOP", "STOP"),  # was CONFIGURATION_ERROR
        ("USJ_CACHE_UNREADABLE", "RETRY", "STOP"),  # P5
        ("LLM_TASK_OUTPUT_INCOMPLETE", "RETRY", NOT_ASSESSED),  # model output
        ("LLM_TASK_OUTPUT_UNLISTED", "RETRY", NOT_ASSESSED),
        ("SOURCE_USFM_PARSER_ERROR", NOT_ASSESSED, NOT_ASSESSED),  # source text
        ("SCOPE_ABSENT_FROM_SOURCE", NOT_ASSESSED, NOT_ASSESSED),
        ("PROJECT_BOOK_FILE_MISSING", NOT_ASSESSED, NOT_ASSESSED),
    ],
)
def test_former_generic_raises_follow_their_own_codes(code: str, first: str, at_cap: str) -> None:
    """Step 3 (RS-13): Run-path raises that used VALIDATION_ERROR and the like now follow their own catalog entry."""
    entry = stop_entry(code)
    assert entry.known and code not in exception_reports.GENERIC_CODES
    disposition = classify_exception(ValidationError("x", code=code))[0]
    assert unit_failure_action(code, disposition, 1) == first
    assert unit_failure_action(code, disposition, 3) == at_cap


def test_unrelated_former_generic_failures_no_longer_share_a_circuit_breaker_bucket() -> None:
    """RS-13: two unrelated units sealed NOT_ASSESSED no longer stop the Run on a third, unrelated failure."""
    prior = ["LLM_TASK_OUTPUT_INCOMPLETE", "LLM_TASK_OUTPUT_INCOMPLETE"]
    assert unit_failure_action("LLM_TASK_OUTPUT_UNLISTED", "TASK_OUTPUT_REJECTED", 1, prior_not_assessed_codes=prior) == "RETRY"


def test_generic_codes_have_a_generic_cause() -> None:
    """The fallback entries do not describe one specific condition the Operator may not have."""
    for code in ("VALIDATION_ERROR", "CONFIGURATION_ERROR", "MEMORY_GOVERNANCE_ERROR"):
        assert "without a specific code" in stop_entry(code).cause, code


# Run-path functions whose raises have their own codes (None: the whole module). Model-output validators
# are left out on purpose: ``provider_output_contract`` re-codes their generic raises as output defects.
_RECODED_RUN_PATHS: dict[str, frozenset[str] | None] = {
    "act_submit.py": frozenset({"_load_control", "verify_sealed_submission"}),
    "act_aggregation.py": frozenset({"aggregate_act_plan"}),
    "plan_continuation.py": None,
    "consolidation.py": None,
    "stc_reporting.py": None,
    "report_authority.py": None,
    "act_common.py": frozenset(
        {
            "load_skill_registry",
            "_assert_project_scope",
            "_assert_enabled",
            "_one_book_file",
            "_select_ol_project",
            "_validate_task_projects",
            "_resolve_bic_lexical_donor",
            "_ensure_task_context",
            "_load_predecessor",
        }
    ),
    "act_evidence.py": frozenset({"_scope_units", "_bounded_sfm_packet", "_write_reference_inventory_usj_packet"}),
    "work_units.py": frozenset({"_validate_records", "records_from_project_result", "validate_exact_primary_coverage"}),
    "jobs.py": frozenset({"_load_job_metadata", "_run_location", "_resolve_run_artifact", "load_run", "_update_run_for_job"}),
    "menu.py": frozenset({"_create_task", "_task_action", "_bic_partitioned_step", "_continue_saw_plan"}),
}
_GENERIC_ERROR_CLASSES = {
    "SageError",
    "ValidationError",
    "ConfigurationError",
    "TransactionError",
    "GenerationError",
    "MemoryGovernanceError",
}


def test_run_path_raises_name_their_own_code() -> None:
    """No raise in a recoded Run path falls back to a generic base code again."""
    import ast

    source_root = ROOT / "src" / "sage"
    codeless: list[str] = []
    for name, functions in _RECODED_RUN_PATHS.items():
        tree = ast.parse((source_root / name).read_text(encoding="utf-8"))
        scopes = (
            [tree]
            if functions is None
            else [
                node
                for node in ast.walk(tree)
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in functions
            ]
        )
        if functions is not None:
            assert {node.name for node in scopes} == set(functions), name
        for scope in scopes:
            for node in ast.walk(scope):
                if not (isinstance(node, ast.Raise) and isinstance(node.exc, ast.Call)):
                    continue
                func = node.exc.func
                called = func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)
                if called in _GENERIC_ERROR_CLASSES and not any(k.arg == "code" for k in node.exc.keywords):
                    codeless.append(f"{name}:{node.lineno}")
    assert codeless == []
