"""Sequential RTC/STC partition-plan continuation helpers."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .atomic import atomic_write_json, atomic_write_text
from .canon import NT_27
from .act_outputs import (
    aggregate_execution_routes,
    render_action_report,
    render_plain_text_from_markdown,
)
from .storage import resolve_persisted_path, storage_layout
from .errors import ValidationError
from .findings import (
    dedupe_findings,
    globalize_ol_review_request_ids,
    globalize_result_finding_ids,
    validate_global_finding_ids,
)
from .hashing import sha256_file
from .human_output import report_language_authority
from .consolidation import consolidate_result_documents
from .registry import EcosystemConfig, load_ecosystem
from .references import analysis_scope_portions, parse_analysis_scope, parse_scope
from .runtime_paths import plan_is_governed, task_is_governed
from .jobs import JobStore
from .report_authority import (
    authority_header,
    chapter_data_path,
    chapter_note_path,
    chapter_report_path,
    write_job_summary,
)
from .platform_commands import render_sage_command
from .local_assistive import maybe_write_report_executive_summary
from .report_translation import ensure_secondary_analysis_report_rendering
from .exception_reports import NOT_ASSESSED, ExceptionRecord, coverage_document, record_exception
from .execution_events import events_for_run
from .source_coverage import source_comparison_status, unique_source_text_issues
from .stc import LEGACY_STC_PLANNER_VERSION, STC_PLANNER_VERSION
from .text_coverage import gap_findings
from .workflow_identity import analysis_reason_code, is_analysis_workflow, legacy_saw_workflow


def _analysis_code(workflow: str, legacy_code: str) -> str:
    """Preserve sealed legacy codes and canonicalize current RTC/STC codes."""
    return (
        legacy_code
        if legacy_saw_workflow(workflow)
        else analysis_reason_code(legacy_code, workflow)
    )


def _report_scope_slug(scope: str) -> str:
    """Render one canonical Scripture scope without altering numeric book codes."""
    selected = parse_analysis_scope(str(scope))
    portions = analysis_scope_portions(selected)
    if len(portions) > 1:
        return "-AND-".join(_report_scope_slug(portion.label()) for portion in portions)
    parsed = portions[0]
    parts = [parsed.book]
    if parsed.start_chapter is None:
        return parsed.book

    parts.append(f"{parsed.start_chapter:03d}")
    if parsed.start_verse is None:
        end_chapter = parsed.end_chapter or parsed.start_chapter
        if end_chapter != parsed.start_chapter:
            parts.append(f"{end_chapter:03d}")
        return "-".join(parts)

    parts.append(f"{parsed.start_verse:03d}")
    end_chapter = parsed.end_chapter or parsed.start_chapter
    end_verse = parsed.end_verse or parsed.start_verse
    if (end_chapter, end_verse) != (parsed.start_chapter, parsed.start_verse):
        if end_chapter != parsed.start_chapter:
            parts.append(f"{end_chapter:03d}")
        parts.append(f"{end_verse:03d}")
    return "-".join(parts)


def _report_book_code(scope: str) -> str:
    """Return the canonical uppercase book component used as a report subdirectory."""
    return parse_analysis_scope(str(scope)).book


def _job_root_from_plan(plan_path: Path) -> Path:
    """Resolve the owning Job directory from a canonical Run plan path."""
    run_root = plan_path.parent.parent
    if plan_path.parent.name != "plans" or run_root.parent.name != "runs":
        raise ValidationError("Analysis report plan is not inside a canonical Job Run", code="RUN_PLAN_STATE_INVALID")
    job_root = run_root.parent.parent
    if (
        job_root.parent.name not in {"rtc", "stc", "saw"}
        or job_root.parent.parent.name != "jobs"
    ):
        raise ValidationError(
            "Analysis report plan is not owned by a canonical RTC/STC Job",
            code="RUN_PLAN_STATE_INVALID",
        )
    return job_root


def _job_reports_root(plan_path: Path) -> Path:
    """Resolve the owning Job's polished Operator report catalog.

    Canonical Job paths live below ``localdata/work/jobs/<tool>/<job>``. Reports are a
    top-level Operator-owned collection below the same data root, so this resolution
    must not infer a Core checkout from the Job path. That also keeps custom
    ``SAGE_DATA_HOME`` locations portable.
    """
    job_root = _job_root_from_plan(plan_path)
    work_root = job_root.parent.parent.parent
    if work_root.name != "work":
        raise ValidationError(
            "Analysis Job is not inside the canonical localdata work root",
            code="RUN_PLAN_STATE_INVALID",
        )
    data_root = work_root.parent
    return data_root / "reports" / job_root.name


def _report_paths_owned_by_other_plans(plan_path: Path) -> set[Path]:
    """Return report paths referenced by other finalized plans in the same Job."""
    job_root = _job_root_from_plan(plan_path)
    owned: set[Path] = set()
    for candidate in (job_root / "runs").glob("*/plans/*.json"):
        if candidate.resolve() == plan_path.resolve():
            continue
        try:
            value = json.loads(candidate.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(value, dict) or value.get("status") != "FINALIZED":
            continue
        for key in ("report_path", "operator_note_text_path", "consolidated_data_path"):
            raw = str(value.get(key) or "").strip()
            if raw:
                owned.add(Path(raw).expanduser().resolve())
        for key in ("report_paths", "operator_note_text_paths", "consolidated_data_paths"):
            for raw in value.get(key, []) if isinstance(value.get(key), list) else []:
                text = str(raw or "").strip()
                if text:
                    owned.add(Path(text).expanduser().resolve())
    return owned


def _report_scope_parts(scope: str) -> tuple[str, ...]:
    """Return the minimal directory parts for one canonical Operator report scope."""
    return (_report_book_code(scope),)


def _append_parts(root: Path, parts: tuple[str, ...]) -> Path:
    """Append governed path parts while rejecting adjacent duplicate directory names."""
    result = root
    previous = result.name.casefold() if result.name else ""
    for part in parts:
        value = str(part).strip()
        if not value:
            raise ValidationError("Generated path contains an empty directory segment", code="RUN_PLAN_STATE_INVALID")
        if value.casefold() == previous:
            continue
        result = result / value
        previous = value.casefold()
    return result


def _report_scope_root(plan_path: Path, scope: str) -> Path:
    """Return the polished report folder without repeated Book/scope directory segments."""
    return _append_parts(_job_reports_root(plan_path), _report_scope_parts(scope))


def _legacy_nested_scope_root(root: Path, scope: str) -> Path:
    """Return the pre-normalization Book/scope directory used by older report layouts."""
    return root / _report_book_code(scope) / _report_scope_slug(scope)


def _prune_empty_generated_directory(path: Path, *, stop: Path) -> None:
    """Remove empty generated directories up to but never including the governed stop root."""
    current = path
    stop_resolved = stop.resolve()
    while current.exists() and current.resolve() != stop_resolved:
        try:
            current.rmdir()
        except OSError:
            break
        current = current.parent


def _reference_chapter(value: str) -> int | None:
    """Return the first chapter encoded in one canonical Scripture reference."""
    try:
        return parse_scope(str(value)).start_chapter
    except ValidationError:
        return None


def _report_chapters(document: dict[str, Any], requested_scope: str) -> list[int]:
    """Return the ordered chapter inventory represented by a finalized analysis result."""
    chapters: set[int] = set()
    coverage_record = document.get("coverage") or {}
    for value in [
        *coverage_record.get("reviewed_references", []),
        *coverage_record.get("not_assessed_references", []),
    ]:
        chapter = _reference_chapter(str(value))
        if chapter is not None:
            chapters.add(chapter)
    for row in document.get("findings", []):
        if isinstance(row, dict):
            chapter = _reference_chapter(str(row.get("target_reference") or ""))
            if chapter is not None:
                chapters.add(chapter)
    parsed = parse_analysis_scope(requested_scope)
    if not chapters:
        for portion in analysis_scope_portions(parsed):
            if portion.start_chapter is not None:
                end = portion.end_chapter or portion.start_chapter
                chapters.update(range(portion.start_chapter, end + 1))
    if not chapters:
        # Whole-book results should normally expose coordinate coverage. Keep a safe
        # single-chapter fallback for one-chapter books rather than omitting reports.
        chapters.add(1)
    return sorted(chapters)


def _row_in_chapter(row: dict[str, Any], chapter: int, *, field: str = "target_reference") -> bool:
    """Return whether one report row starts in the requested chapter."""
    return _reference_chapter(str(row.get(field) or "")) == chapter


def _chapter_document(document: dict[str, Any], *, book: str, chapter: int) -> dict[str, Any]:
    """Project one consolidated analysis document into one Operator-facing chapter document."""
    result = dict(document)
    findings = [
        dict(row) for row in document.get("findings", [])
        if isinstance(row, dict) and _row_in_chapter(row, chapter)
    ]
    coverage = [
        str(value) for value in list((document.get("coverage") or {}).get("reviewed_references", []))
        if _reference_chapter(str(value)) == chapter
    ]
    not_assessed = [
        str(value) for value in list((document.get("coverage") or {}).get("not_assessed_references", []))
        if _reference_chapter(str(value)) == chapter
    ]
    chapter_exceptions = [
        dict(row) for row in document.get("exceptions", [])
        if isinstance(row, dict)
        and any(_reference_chapter(str(value)) == chapter for value in row.get("coordinates", []))
    ]
    advisories = [
        dict(row) for row in document.get("versification_advisories", [])
        if isinstance(row, dict) and _reference_chapter(str(row.get("scope") or row.get("reference") or "")) == chapter
    ]
    source_issues = unique_source_text_issues(
        dict(row)
        for row in document.get("source_text_issues", [])
        if isinstance(row, dict)
        and _reference_chapter(str(row.get("reference") or row.get("scope") or "")) == chapter
    )
    events: list[dict[str, Any]] = []
    for row in document.get("execution_events", []):
        if not isinstance(row, dict):
            continue
        coordinate = str(row.get("work_unit_scope") or row.get("requested_scope") or "")
        event_chapter = _reference_chapter(coordinate)
        if event_chapter in {None, chapter}:
            events.append(dict(row))
    result["scope"] = f"{book} {chapter}"
    result["coverage"] = coverage_document(coverage, not_assessed, findings_present=bool(findings))
    result["exceptions"] = chapter_exceptions
    result["findings"] = findings
    result["finding_count"] = len(findings)
    chapter_finding_ids = {str(row.get("finding_id") or "") for row in findings}
    receipts: list[dict[str, Any]] = []
    for row in document.get("review_receipts", []):
        if not isinstance(row, dict):
            continue
        refs = [str(value) for value in row.get("reviewed_references", []) if _reference_chapter(str(value)) == chapter]
        if refs:
            item = dict(row)
            item["reviewed_references"] = refs
            receipts.append(item)
    result["review_receipts"] = receipts
    result["ol_review_requests"] = [
        dict(row) for row in document.get("ol_review_requests", [])
        if isinstance(row, dict) and _row_in_chapter(row, chapter)
    ]
    result["ol_resolutions"] = [
        dict(row) for row in document.get("ol_resolutions", [])
        if isinstance(row, dict) and _row_in_chapter(row, chapter)
    ]
    result["resolved_ol_request_ids"] = [
        str(row.get("request_id") or "") for row in result["ol_resolutions"]
        if str(row.get("request_id") or "").strip()
    ]
    result["structural_adjudications"] = [
        dict(row) for row in document.get("structural_adjudications", [])
        if isinstance(row, dict) and str(row.get("finding_id") or "") in chapter_finding_ids
    ]
    result["work_units"] = [
        dict(row) for row in document.get("work_units", [])
        if isinstance(row, dict) and _reference_chapter(str(row.get("scope") or "")) == chapter
    ]
    result["versification_advisories"] = advisories
    result["source_text_issues"] = source_issues
    result["source_comparison_status"] = source_comparison_status(source_issues)
    result["execution_events"] = events
    # Secondary renderings are regenerated per chapter so their finding inventory is exact.
    result.pop("report_renderings", None)
    return result


def _chapter_bundle_paths(
    config: EcosystemConfig,
    plan_path: Path,
    *,
    book: str,
    chapter: int,
    report_id: str,
) -> tuple[Path, Path, Path]:
    """Return chapter paths that expose the canonical report/operation identity."""
    job_root = _job_root_from_plan(plan_path)
    operation = str(report_id or "").strip().upper()
    if operation not in {"RTC", "STC"}:
        raise ValidationError(f"Unsupported analysis report ID: {report_id!r}", code="REPORT_PUBLICATION_INVALID")
    store = JobStore(config.root, config.settings_path)
    job = store.load_job(job_root.name)
    run_id = plan_path.parent.parent.name
    run = store.load_run(job, run_id)
    return (
        chapter_report_path(storage_layout(config.root).reports_root, job, run, book, chapter),
        chapter_note_path(storage_layout(config.root).reports_root, job, run, book, chapter),
        chapter_data_path(job, run, book, chapter),
    )


def _write_chapter_report_bundles(
    config: EcosystemConfig,
    plan_path: Path,
    documents: list[dict[str, Any]],
    source_paths: list[Path],
    *,
    requested_scope: str,
) -> dict[str, Any]:
    """Write reports by projecting raw result documents to one chapter before consolidation."""
    book = _report_book_code(requested_scope)
    chapters = sorted(
        {
            chapter
            for document in documents
            for chapter in _report_chapters(
                document, str(document.get("scope") or requested_scope)
            )
        }
    )
    report_paths: list[str] = []
    note_paths: list[str] = []
    data_paths: list[str] = []
    store = JobStore(config.root, config.settings_path)
    job = store.load_job(_job_root_from_plan(plan_path).name)
    run = store.load_run(job, plan_path.parent.parent.name)
    for chapter in chapters:
        chapter_pairs = [
            (document, source_path)
            for document, source_path in zip(documents, source_paths, strict=True)
            if chapter
            in _report_chapters(document, str(document.get("scope") or requested_scope))
        ]
        chapter_sources = [
            _chapter_document(document, book=book, chapter=chapter)
            for document, _ in chapter_pairs
        ]
        chapter_paths = [source_path for _, source_path in chapter_pairs]
        chapter_doc = consolidate_result_documents(chapter_sources, source_paths=chapter_paths)
        authority = report_language_authority(
            config.human_output.logs_and_reports,
            operator_language=config.human_output.operator_language,
        )
        if authority:
            chapter_doc["language_authority"] = authority
        has_ol_evidence = bool(
            chapter_doc.get("ol_review_requests")
            or chapter_doc.get("ol_resolutions")
            or any(
                str(row.get("original_language_evidence") or "").strip()
                for row in chapter_doc.get("findings", [])
                if isinstance(row, dict)
            )
        )
        family = None
        if has_ol_evidence:
            family = "GRK" if book in NT_27 else "HEB"
        chapter_doc["authority_header"] = list(
            authority_header(
                job,
                run,
                family=family,
                fingerprints=dict(chapter_doc.get("resource_fingerprints") or {}),
            )
        )
        report_path, note_path, data_path = _chapter_bundle_paths(
            config,
            plan_path,
            book=book,
            chapter=chapter,
            report_id=str(chapter_doc.get("operation") or ""),
        )
        report_path.parent.mkdir(parents=True, exist_ok=True)
        data_path.parent.mkdir(parents=True, exist_ok=True)
        chapter_doc = ensure_secondary_analysis_report_rendering(config.root, report_path, chapter_doc)
        markdown = render_action_report(chapter_doc)
        atomic_write_text(report_path, markdown)
        atomic_write_text(note_path, render_plain_text_from_markdown(markdown))
        atomic_write_json(data_path, chapter_doc)
        report_paths.append(str(report_path))
        note_paths.append(str(note_path))
        data_paths.append(str(data_path))
    summary_path = write_job_summary(
        storage_layout(config.root).reports_root,
        job,
        report_paths=[Path(value) for value in report_paths],
    )
    return {
        "report_directory": str(_append_parts(_job_reports_root(plan_path), (book,))),
        "report_paths": report_paths,
        "operator_note_text_paths": note_paths,
        "consolidated_data_paths": data_paths,
        "report_path": report_paths[0] if report_paths else None,
        "operator_note_text_path": note_paths[0] if note_paths else None,
        "consolidated_data_path": data_paths[0] if data_paths else None,
        "job_summary_path": str(summary_path),
    }



def _chapter_result_documents(
    plan_path: Path,
    scope: str,
    *,
    current_path: Path | None = None,
    current_document: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], list[Path]]:
    """Load every finalized raw result for the same Job and Scripture book."""
    job_root = _job_root_from_plan(plan_path)
    requested_book = parse_analysis_scope(scope).book
    rows: list[tuple[Path, dict[str, Any]]] = []
    current_resolved = current_path.resolve() if current_path is not None else None
    for candidate in sorted((job_root / "runs").glob("*/plans/*.json")):
        try:
            plan = _load_object(candidate, "finalized Job report plan")
        except ValidationError:
            continue
        if plan.get("plan_type") not in {"RTC_COMPOSITE", "SAW_RTC_COMPOSITE"}:
            continue
        if plan.get("status") != "FINALIZED":
            continue
        try:
            candidate_book = parse_analysis_scope(
                str(plan.get("requested_scope") or "")
            ).book
        except ValidationError:
            continue
        if candidate_book != requested_book:
            continue
        raw_path = Path(str(plan.get("aggregate_path", ""))).expanduser()
        if not raw_path.is_absolute():
            work_root = job_root.parent.parent.parent
            raw_path = (work_root.parent / raw_path).resolve()
        else:
            raw_path = raw_path.resolve()
        if not raw_path.is_file() or raw_path == current_resolved:
            continue
        rows.append((raw_path, _load_object(raw_path, "finalized Job result")))
    if current_path is not None and current_document is not None:
        rows.append((current_path.resolve(), dict(current_document)))
    if not rows:
        raise ValidationError(
            "Chapter consolidation found no finalized Job result data",
            code="REPORT_PUBLICATION_INVALID",
        )
    return [row[1] for row in rows], [row[0] for row in rows]


def _ensure_finalized_report_layout(
    config: EcosystemConfig,
    path: Path,
    plan: dict[str, Any],
) -> dict[str, Any]:
    """Regenerate finalized human reports into the canonical per-chapter layout."""
    job_root = _job_root_from_plan(path)
    requested_scope = str(plan.get("requested_scope") or "SCOPE")
    aggregate_path = Path(str(plan.get("aggregate_path") or "")).expanduser()
    if not aggregate_path.is_absolute():
        aggregate_path = (config.root / aggregate_path).resolve()
    if not aggregate_path.is_file():
        raise ValidationError(
            "Finalized composite RTC plan is missing its aggregate result",
            code="REPORT_PUBLICATION_INVALID",
        )
    document = _load_object(aggregate_path, "composite RTC aggregate")
    documents, source_paths = _chapter_result_documents(
        path,
        requested_scope,
        current_path=aggregate_path,
        current_document=document,
    )
    bundle = _write_chapter_report_bundles(
        config, path, documents, source_paths, requested_scope=requested_scope
    )
    canonical = {Path(value).resolve() for key in ("report_paths", "operator_note_text_paths") for value in bundle.get(key, [])}
    other_owned = _report_paths_owned_by_other_plans(path)
    for key in ("report_path", "operator_note_text_path"):
        raw = str(plan.get(key) or "").strip()
        if not raw:
            continue
        legacy = Path(raw).expanduser()
        if not legacy.is_absolute():
            legacy = (config.root / legacy).resolve()
        if legacy.is_file() and legacy.resolve() not in canonical and legacy.resolve() not in other_owned:
            resolved = legacy.resolve()
            reports_root = _job_reports_root(path).resolve()
            plan_root = path.parent.resolve()
            if resolved.is_relative_to(reports_root):
                legacy.unlink()
                _prune_empty_generated_directory(legacy.parent, stop=reports_root)
            elif resolved.is_relative_to(plan_root):
                # Older builds wrote operator-facing artifacts beside the plan JSON.
                legacy.unlink()
    # Remove obsolete report-data files from older nested layouts after canonical regeneration.
    canonical_data = {Path(value).resolve() for value in bundle.get("consolidated_data_paths", [])}
    report_data_root = (job_root / "report_data").resolve()
    legacy_data_values: list[str] = []
    singular_data = str(plan.get("consolidated_data_path") or "").strip()
    if singular_data:
        legacy_data_values.append(singular_data)
    if isinstance(plan.get("consolidated_data_paths"), list):
        legacy_data_values.extend(str(value or "").strip() for value in plan["consolidated_data_paths"])
    for raw in dict.fromkeys(value for value in legacy_data_values if value):
        legacy = Path(raw).expanduser()
        if not legacy.is_absolute():
            legacy = (config.root / legacy).resolve()
        resolved = legacy.resolve()
        if not legacy.is_file() or resolved in canonical_data or resolved in other_owned:
            continue
        try:
            resolved.relative_to(report_data_root)
        except ValueError:
            continue
        legacy.unlink()
        _prune_empty_generated_directory(legacy.parent, stop=report_data_root)

    # Remove obsolete nested report_data directories only when emptied by canonical regeneration.
    report_data_book = job_root / "report_data" / _report_book_code(requested_scope)
    if report_data_book.is_dir():
        for child in sorted(report_data_book.iterdir()):
            if child.is_dir():
                _prune_empty_generated_directory(child, stop=report_data_book)
    plan.update(bundle)
    atomic_write_json(path, plan)
    return plan



def _load_object(path: Path, label: str) -> dict[str, Any]:
    """Load one JSON object with a bounded error surface."""
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValidationError(f"Invalid {label}: {exc}", code="RUN_PLAN_STATE_INVALID") from exc
    if not isinstance(value, dict):
        raise ValidationError(f"{label} must contain one JSON object", code="RUN_PLAN_STATE_INVALID")
    return dict(value)


def _continue_partitioned_plan(config: EcosystemConfig, plan_path: Path) -> dict[str, Any]:
    """Return the next sequential analysis work unit or aggregation action."""
    path = plan_path.expanduser().resolve()
    plan = _load_object(path, "analysis continuation plan")
    workflow = str(plan.get("workflow") or "").strip().lower()
    if not is_analysis_workflow(workflow):
        raise ValidationError("Only RTC/STC or sealed legacy SAW plans can be continued", code="RUN_PLAN_STATE_INVALID")
    if not plan_is_governed(config.workflow(workflow), path):
        raise ValidationError(
            "Analysis continuation plan must be inside its governed plans directory",
            code="RUN_PLAN_STATE_INVALID",
        )
    if plan.get("status") == "FINALIZED":
        publication: dict[str, Any] = {}
        if str(plan.get("operation") or "").lower() == "stc":
            from .stc_reporting import publish_stc_plan_reports

            publication = publish_stc_plan_reports(config, path, plan)
            plan.update(publication)
            atomic_write_json(path, plan)
        return {
            "schema_version": "1.0",
            "status": "COMPLETE",
            "plan_id": plan.get("plan_id"),
            "plan_path": str(path),
            "aggregate_path": plan.get("aggregate_path"),
            **publication,
        }
    if plan.get("status") != "PARTITIONED":
        raise ValidationError(
            "Only PARTITIONED or FINALIZED analysis plans can be continued",
            code="RUN_PLAN_STATE_INVALID",
        )
    units = plan.get("work_units")
    if not isinstance(units, list) or not units or any(not isinstance(unit, dict) for unit in units):
        raise ValidationError(
            "Analysis plan work_units must be a nonempty list of objects",
            code="RUN_PLAN_STATE_INVALID",
        )
    # A missing STC version identifies the frozen pre-V2 exact-local contract.
    stc_planner_version: str | None = None
    if str(plan.get("operation") or "").lower() == "stc":
        stc_planner_version = str(
            plan.get("stc_planner_version") or LEGACY_STC_PLANNER_VERSION
        )
        if stc_planner_version not in {
            STC_PLANNER_VERSION,
            LEGACY_STC_PLANNER_VERSION,
        }:
            raise ValidationError(
                f"Unsupported persisted STC planner version: {stc_planner_version}",
                code="STC_PLANNER_VERSION_UNSUPPORTED",
            )

    states: list[dict[str, Any]] = []
    first_unfinished: int | None = None
    finalized_after_gap: list[str] = []
    for index, unit in enumerate(units):
        manifest_path = resolve_persisted_path(
            config.root, str(unit.get("manifest_path", "")), "analysis work-unit manifest"
        )
        if not task_is_governed(config.workflow(workflow), manifest_path.parent):
            raise ValidationError(
                "Analysis work-unit manifest escapes the governed task root",
                code="EXTERNAL_PATH_ESCAPE",
            )
        if stc_planner_version is not None:
            manifest_document = _load_object(
                manifest_path,
                f"STC work-unit manifest for {unit.get('unit_id')}",
            )
            manifest_version = str(
                manifest_document.get("stc_planner_version")
                or LEGACY_STC_PLANNER_VERSION
            )
            if manifest_version != stc_planner_version:
                raise ValidationError(
                    "STC work-unit planner version differs from its immutable plan",
                    code="RESULT_COVERAGE_DRIFT",
                )
        submission_path = manifest_path.parent / "validation" / "submission.json"
        status = "CREATED"
        submission_sha256 = None
        if submission_path.is_file():
            submission = _load_object(submission_path, f"submission for {unit.get('unit_id')}")
            status = str(submission.get("status", "UNKNOWN"))
            submission_sha256 = sha256_file(submission_path)
        finalized = status in {"FINALIZED", NOT_ASSESSED}
        if not finalized and first_unfinished is None:
            first_unfinished = index
        elif finalized and first_unfinished is not None:
            finalized_after_gap.append(str(unit.get("unit_id")))
        state = {
            "index": index + 1,
            "unit_id": unit.get("unit_id"),
            "task_id": unit.get("task_id"),
            "scope": unit.get("scope"),
            "status": status,
            "manifest_path": str(manifest_path),
            "submission_sha256": submission_sha256,
        }
        for key in (
            "review_portion_id",
            "review_portion_index",
            "review_portion_total",
            "review_portion_scope",
            "parent_review_portion_id",
            "stage_case_index",
            "stage_case_total",
        ):
            if unit.get(key) is not None:
                state[key] = unit[key]
        states.append(state)
    if finalized_after_gap:
        raise ValidationError(
            "Analysis plan contains finalized work units after an unfinished predecessor",
            code=_analysis_code(workflow, "SAW_SEQUENTIAL_ORDER_VIOLATION"),
            next_action="Resolve the earliest unfinished unit before continuing later units.",
            details={"out_of_order_units": finalized_after_gap},
        )
    if first_unfinished is None:
        return {
            "schema_version": "1.0",
            "status": "READY_TO_AGGREGATE",
            "plan_id": plan.get("plan_id"),
            "plan_path": str(path),
            "completed_units": len(states),
            "total_units": len(states),
            "aggregate_command": render_sage_command(["task", "aggregate", "--plan", path]),
            "work_units": states,
        }
    next_unit = states[first_unfinished]
    return {
        "schema_version": "1.0",
        "status": "NEXT_WORK_UNIT",
        "plan_id": plan.get("plan_id"),
        "plan_path": str(path),
        "completed_units": first_unfinished,
        "total_units": len(states),
        "next_unit": next_unit,
        "act_path": str(Path(next_unit["manifest_path"]).parent / "ACT.md"),
        "submit_command": render_sage_command(
            ["task", "submit", "--task", next_unit["manifest_path"]]
        ),
        "work_units": states,
    }


def _composite_stage_result(config: EcosystemConfig, stage: dict[str, Any]) -> tuple[str, str | None, dict[str, Any] | None]:
    """Return state, result path, and continuation details for one composite RTC stage."""
    if stage.get("kind") == "TASK":
        manifest = resolve_persisted_path(
            config.root, str(stage.get("manifest_path", "")), "composite stage manifest"
        )
        submission = manifest.parent / "validation" / "submission.json"
        normalized = manifest.parent / "validation" / "normalized-findings.json"
        if not submission.is_file():
            manifest_document = _load_object(manifest, "composite stage manifest")
            next_unit = {
                "unit_id": manifest_document.get("work_unit_id") or stage.get("stage"),
                "scope": manifest_document.get("scope"),
                "manifest_path": str(manifest),
            }
            for key in (
                "review_portion_id",
                "review_portion_index",
                "review_portion_total",
                "review_portion_scope",
                "parent_review_portion_id",
                "stage_case_index",
                "stage_case_total",
            ):
                if manifest_document.get(key) is not None:
                    next_unit[key] = manifest_document[key]
            return "PENDING", None, {
                "schema_version": "1.0",
                "status": "NEXT_WORK_UNIT",
                "next_unit": next_unit,
                "act_path": str(manifest.parent / "ACT.md"),
                "submit_command": render_sage_command(["task", "submit", "--task", manifest]),
            }
        receipt = _load_object(submission, f"submission for {stage.get('stage')}")
        if receipt.get("status") == NOT_ASSESSED:
            return NOT_ASSESSED, str(manifest.parent / "validation" / "not-assessed.json"), None
        if receipt.get("status") != "FINALIZED" or not normalized.is_file():
            raise ValidationError(
                f"Composite RTC stage {stage.get('stage')} is not FINALIZED",
                code="RTC_FINALIZE_STATE_INVALID",
            )
        return "FINALIZED", str(normalized), None
    if stage.get("kind") == "PARTITIONED_PLAN":
        child = resolve_persisted_path(
            config.root, str(stage.get("plan_path", "")), "composite stage plan"
        )
        child_plan = _load_object(child, f"partition plan for {stage.get('stage')}")
        if child_plan.get("status") == "FINALIZED":
            aggregate = child_plan.get("aggregate_path")
            if not aggregate:
                raise ValidationError(
                    "Finalized partition plan is missing aggregate_path",
                    code="RTC_FINALIZE_STATE_INVALID",
                )
            return "FINALIZED", str(aggregate), None
        continuation = _continue_partitioned_plan(config, child)
        if continuation.get("status") == "READY_TO_AGGREGATE":
            continuation["aggregate_plan_path"] = str(child)
        return "PENDING", None, continuation
    raise ValidationError(
        f"Unsupported composite RTC stage kind: {stage.get('kind')}",
        code="RTC_FINALIZE_STATE_INVALID",
    )




def _run_versification_advisories(plan_path: Path) -> list[dict[str, Any]]:
    """Load non-blocking RTC VRS advisories captured before Run creation."""
    path = plan_path.parent.parent / "diagnostics" / "VERSIFICATION-ADVISORIES.json"
    if not path.is_file():
        return []
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    rows = payload.get("advisories", []) if isinstance(payload, dict) else []
    return [dict(row) for row in rows if isinstance(row, dict)]


def _split_ol_requests_by_text(
    config: EcosystemConfig,
    plan: dict[str, Any],
    requests: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Split OL requests into those the OL text can serve and those in a chapter with an OL compile defect.

    Chapter granularity matches the OL packet's own parser check: a defect anywhere in a chapter makes that
    chapter's OL text unusable. A defect not tied to a chapter makes every request unavailable.
    """
    from .act_common import _select_ol_project
    from .scripture import compile_project_scope, issue_chapters

    workflow_name = str(plan.get("workflow") or "rtc")
    scope = parse_analysis_scope(str(plan["requested_scope"]))
    _, ol_project = _select_ol_project(
        config, scope, required=False, workflow=workflow_name, job_id=str(plan.get("job_id") or "") or None
    )
    if ol_project is None:
        return requests, []
    compiled = compile_project_scope(config, ol_project, scope)
    issues = [dict(row) for row in compiled.get("issues") or []] if compiled.get("status") == "BLOCKED" else []
    if not issues:
        return requests, []
    routable: list[dict[str, Any]] = []
    unavailable: list[dict[str, Any]] = []
    for request in requests:
        target = str(request.get("target_reference") or "").strip()
        try:
            target_scope = parse_scope(target)
        except ValidationError:
            # An unusable target fails in the OL stage itself, exactly as before.
            routable.append(request)
            continue
        target_chapters = set(
            range(target_scope.start_chapter, (target_scope.end_chapter or target_scope.start_chapter) + 1)
        ) if target_scope.start_chapter is not None else None
        defects = [
            issue for issue in issues
            if (located := issue_chapters(issue, scope.book)) is None
            or target_chapters is None
            or bool(located & target_chapters)
        ]
        if not defects:
            routable.append(request)
            continue
        unavailable.append({
            "request_id": str(request.get("request_id") or ""),
            "target_reference": target,
            "code": _analysis_code(workflow_name, "SAW_OL_TEXT_UNAVAILABLE"),
            "message": (
                f"Original-language review of {target} was requested, but {ol_project.project_id} has a "
                f"compile defect there ({defects[0].get('code', 'UNKNOWN')}: {defects[0].get('message', '')}); "
                "it was not adjudicated."
            ),
        })
    return routable, unavailable


def _finalize_composite_rtc(config: EcosystemConfig, path: Path, plan: dict[str, Any]) -> dict[str, Any]:
    """Merge completed RTC stages and render deterministic Operator-facing outputs."""
    findings: list[dict[str, Any]] = []
    adjudications: list[dict[str, Any]] = []
    receipts: list[dict[str, Any]] = []
    coverage_refs: list[str] = []
    stage_results: list[dict[str, Any]] = []
    execution_sources: list[dict[str, Any]] = []
    ol_review_requests: list[dict[str, Any]] = []
    ol_resolutions: list[dict[str, Any]] = []
    resource_bindings: dict[str, Any] = {}
    resource_display_names: dict[str, Any] = {}
    source_issue_rows: list[dict[str, Any]] = []
    exception_rows: list[dict[str, Any]] = []
    not_assessed_by_stage: dict[str, list[str]] = {}
    for stage in plan.get("stages", []):
        state, result_path, _ = _composite_stage_result(config, stage)
        if state == NOT_ASSESSED and result_path:
            evidence = _load_object(Path(result_path), f"NOT_ASSESSED evidence for {stage.get('stage')}")
            exception_rows.append(dict(evidence["exception"]))
            coordinates = [
                str(value)
                for value in [
                    *evidence["exception"].get("coordinates", []),
                    *evidence.get("expected_references", []),
                ]
            ]
            if stage.get("stage") == "SELECTIVE_OL_ADJUDICATION":
                # The deferred conflicts stay visible: their target verses are not assessed.
                coordinates.extend(
                    str(row.get("target_reference", "")).strip()
                    for row in ol_review_requests
                    if str(row.get("target_reference", "")).strip()
                )
            not_assessed_by_stage[str(stage.get("stage"))] = list(dict.fromkeys(coordinates))
            if not exception_rows[-1].get("coordinates"):
                exception_rows[-1]["coordinates"] = not_assessed_by_stage[str(stage.get("stage"))]
            stage_results.append({"stage": stage.get("stage"), "result_path": result_path, "status": NOT_ASSESSED})
            continue
        if state != "FINALIZED" or not result_path:
            raise ValidationError(
                "Cannot finalize composite RTC before every created stage is FINALIZED",
                code="RTC_FINALIZE_STATE_INVALID",
            )
        result = _load_object(Path(result_path), f"composite result for {stage.get('stage')}")
        execution_sources.append(result)
        stage_results.append({"stage": stage.get("stage"), "result_path": result_path})
        if not resource_bindings and isinstance(result.get("resource_bindings"), dict):
            resource_bindings = dict(result["resource_bindings"])
        if not resource_display_names and isinstance(result.get("resource_display_names"), dict):
            resource_display_names = dict(result["resource_display_names"])
        source_issue_rows.extend(
            dict(row)
            for row in result.get("source_text_issues", [])
            if isinstance(row, dict)
        )
        refs = list((result.get("coverage") or {}).get("reviewed_references", []))
        exception_rows.extend(dict(row) for row in result.get("exceptions", []) if isinstance(row, dict))
        if stage.get("stage") == "REFERENCE_TEXT_COMPARISON":
            coverage_refs = refs
        stage_not_assessed = [
            str(value) for value in (result.get("coverage") or {}).get("not_assessed_references", [])
        ]
        if stage_not_assessed:
            not_assessed_by_stage[str(stage.get("stage"))] = stage_not_assessed
        globalized = globalize_result_finding_ids(
            result,
            unit_id=f"{plan['plan_id']}-{stage.get('stage')}",
            run_id=str(plan.get("run_id") or plan.get("plan_id") or "RUN"),
            prefix=str(plan.get("workflow") or "rtc").upper(),
        )
        receipts.extend(globalized.get("review_receipts", []))
        adjudications.extend(globalized.get("structural_adjudications", []))
        ol_review_requests.extend(globalized.get("ol_review_requests", []))
        ol_resolutions.extend(globalized.get("ol_resolutions", []))
        findings.extend(globalized.get("findings", []))
    source_issue_rows.extend(dict(row) for row in plan.get("coverage_gap_issues") or [] if isinstance(row, dict))
    source_issue_rows = unique_source_text_issues(source_issue_rows)
    deterministic = [dict(row) for row in plan.get("deterministic_findings") or [] if isinstance(row, dict)]
    covered = {str(row.get("target_reference") or "") for row in deterministic}
    # Every WIP/REFERENCE text gap becomes a reviewable STRUCTURE finding, once per coordinate.
    deterministic.extend(
        row
        for row in gap_findings(source_issue_rows)
        if row["target_reference"] not in covered
        and not any(
            row["target_reference"] == str(finding.get("target_reference") or "")
            and str(finding.get("category") or "").upper() == "STRUCTURE"
            for finding in findings
        )
    )
    if deterministic:
        # Structural candidates decided in code at composite creation join the model findings here.
        findings.extend(
            globalize_result_finding_ids(
                {"findings": deterministic},
                unit_id=f"{plan['plan_id']}-DETERMINISTIC",
                run_id=str(plan.get("run_id") or plan.get("plan_id") or "RUN"),
                prefix=str(plan.get("workflow") or "rtc").upper(),
            )["findings"]
        )
    findings, duplicate_findings = dedupe_findings(findings)
    validate_global_finding_ids(findings)
    for row in plan.get("ol_unavailable_requests") or []:
        if not isinstance(row, dict) or not str(row.get("target_reference") or "").strip():
            continue
        target = str(row["target_reference"]).strip()
        exception_rows.append(
            ExceptionRecord(
                tool=str(plan.get("workflow") or "rtc").upper(),
                code=str(row.get("code") or "RTC_OL_TEXT_UNAVAILABLE"),
                message=str(row.get("message") or f"Original-language review of {target} was not adjudicated."),
                effect=NOT_ASSESSED,
                run_id=str(plan.get("run_id") or "") or None,
                job_id=str(plan.get("job_id") or "") or None,
                work_unit=str(row.get("request_id") or "") or None,
                stage="SELECTIVE_OL_ADJUDICATION",
                coordinates=(target,),
            ).to_dict()
        )
        not_assessed_by_stage.setdefault("SELECTIVE_OL_ADJUDICATION", []).append(target)
    # A coordinate any stage could not assess is not assessed, even when the meaning stage reviewed it;
    # otherwise a lost structural or OL adjudication would disappear behind COMPLETE coverage.
    not_assessed_refs = list(
        dict.fromkeys(ref for refs in not_assessed_by_stage.values() for ref in refs)
    )
    coverage_refs = [ref for ref in coverage_refs if ref not in set(not_assessed_refs)]
    if not coverage_refs and not not_assessed_refs:
        raise ValidationError(
            "Composite RTC finalization is missing meaning-stage coordinate coverage",
            code="RTC_FINALIZE_STATE_INVALID",
        )
    source_issue_rows = unique_source_text_issues(source_issue_rows)
    document = {
        "schema_version": "2.0",
        "task_id": plan["plan_id"],
        "job_id": plan["job_id"],
        "run_id": plan["run_id"],
        "workflow": str(plan.get("workflow") or "rtc").lower(),
        "operation": "rtc",
        "ol_referral_contract": plan.get("ol_referral_contract"),
        "review_portions": list(plan.get("review_portions") or []),
        "resource_bindings": resource_bindings,
        "resource_display_names": resource_display_names,
        "stage": "COMPOSITE_FINALIZED",
        "scope": plan["requested_scope"],
        "focus": None,
        "check_type": None,
        "answer": "",
        "coverage": coverage_document(coverage_refs, not_assessed_refs, findings_present=bool(findings)),
        "exceptions": exception_rows,
        "review_receipts": receipts,
        "structural_adjudications": adjudications,
        "ol_review_requests": ol_review_requests,
        "ol_resolutions": ol_resolutions,
        "resolved_ol_request_ids": [str(row.get("request_id", "")) for row in ol_resolutions],
        "findings": findings,
        "finding_count": len(findings),
        "deduplicated_finding_ids": [str(row.get("finding_id") or "") for row in duplicate_findings],
        "source_comparison_status": source_comparison_status(source_issue_rows),
        "source_text_issues": source_issue_rows,
        "versification_advisories": _run_versification_advisories(path),
        "execution_events": events_for_run(path.parent.parent),
        "execution_routes": aggregate_execution_routes(execution_sources),
    }
    authority = report_language_authority(
        config.human_output.logs_and_reports,
        operator_language=config.human_output.operator_language,
    )
    if authority:
        document["language_authority"] = authority
    final_path = path.with_name(f"{plan['plan_id']}-final.json")
    atomic_write_json(final_path, document)
    documents, source_paths = _chapter_result_documents(
        path,
        str(plan["requested_scope"]),
        current_path=final_path,
        current_document=document,
    )
    bundle = _write_chapter_report_bundles(
        config, path, documents, source_paths, requested_scope=str(plan["requested_scope"])
    )
    # Optional assistive executive summaries remain bounded to the first chapter report.
    if bundle.get("report_path") and bundle.get("consolidated_data_path"):
        first_chapter = _load_object(Path(str(bundle["consolidated_data_path"])), "chapter report data")
        maybe_write_report_executive_summary(config.root, Path(str(bundle["report_path"])), first_chapter)
    plan["status"] = "FINALIZED"
    plan["aggregate_path"] = str(final_path)
    plan.update(bundle)
    plan["stage_results"] = stage_results
    atomic_write_json(path, plan)
    return {
        "schema_version": "1.0",
        "status": "COMPLETE",
        "plan_id": plan["plan_id"],
        "plan_path": str(path),
        "aggregate_path": str(final_path),
        **bundle,
        "finding_count": len(findings),
        "consolidation_status": "CHAPTER_SCOPED",
    }


def _continue_rtc_composite(config: EcosystemConfig, path: Path, plan: dict[str, Any]) -> dict[str, Any]:
    """Advance one composite RTC plan by exactly one governed stage/action."""
    stages = plan.get("stages")
    if not isinstance(stages, list) or not stages or any(not isinstance(item, dict) for item in stages):
        raise ValidationError("Composite RTC plan has no valid stage inventory", code="RUN_PLAN_STATE_INVALID")
    current = stages[-1]
    state, result_path, continuation = _composite_stage_result(config, current)
    stage_name = str(current.get("stage"))
    if state == NOT_ASSESSED and stage_name != "STRUCTURAL_ADJUDICATION":
        # Meaning or OL stages that could not be assessed are terminal; finalization reports their coordinates.
        return _finalize_composite_rtc(config, path, plan)
    if state not in {"FINALIZED", NOT_ASSESSED}:
        assert continuation is not None
        return {**continuation, "plan_id": plan.get("plan_id"), "plan_path": str(path), "composite_stage": current.get("stage")}

    expected_requests: list[dict[str, Any]] = []
    stage_references: list[str] = []
    if stage_name == "STRUCTURAL_ADJUDICATION":
        # The meaning stage still reviews the whole scope when structural adjudication was NOT_ASSESSED.
        next_stage = "REFERENCE_TEXT_COMPARISON"
        expected_ids: list[str] = []
        predecessor_files = [str(result_path)] if state == "FINALIZED" else []
    elif stage_name == "REFERENCE_TEXT_COMPARISON":
        # Keep OL referrals attached to their immutable parent review portions.
        meaning = _load_object(Path(str(result_path)), "RTC meaning-stage result")
        from .act_tasks import review_portion_for_reference

        requests = globalize_ol_review_request_ids(
            list(meaning.get("ol_review_requests", [])),
            unit_id=f"{plan['plan_id']}-{stage_name}",
            run_id=str(plan.get("run_id") or plan["plan_id"]),
            prefix=str(plan.get("workflow") or "rtc").upper(),
        )
        review_portions = [
            dict(item)
            for item in plan.get("review_portions", [])
            if isinstance(item, dict)
        ]
        if requests and not review_portions:
            review_portions = [
                {
                    "review_portion_id": f"{plan['plan_id']}-P001",
                    "review_portion_index": 1,
                    "review_portion_total": 1,
                    "review_portion_scope": str(plan["requested_scope"]),
                }
            ]
        for request in requests:
            progress = review_portion_for_reference(
                review_portions,
                str(request.get("target_reference") or ""),
                workflow=str(plan.get("workflow") or "rtc"),
            )
            request.update(progress)
            request["parent_review_portion_id"] = progress["review_portion_id"]
        drift_state = str(
            dict((plan.get("rtc_policy") or {}).get("original_language") or {}).get(
                "source_text_drift_adjudication", "PROHIBITED"
            )
        ).upper()
        if requests and drift_state != "ENABLED":
            # Outputs sealed before the submit-time policy check: report the requests and finish the
            # composite instead of failing every Continue against an already FINALIZED meaning task.
            workflow_name = str(plan.get("workflow") or "rtc")
            for request in requests:
                record_exception(
                    path.parent.parent,
                    ExceptionRecord(
                        tool=workflow_name.upper(),
                        code=_analysis_code(workflow_name, "SAW_OL_REQUEST_PROHIBITED"),
                        message=(
                            "Original-language review was requested but source-text drift adjudication is "
                            "prohibited for this Run; the request was not routed."
                        ),
                        effect="FLAGGED",
                        run_id=str(plan.get("run_id") or "") or None,
                        job_id=str(plan.get("job_id") or "") or None,
                        work_unit=str(request.get("request_id") or "") or None,
                        stage=stage_name,
                        coordinates=(str(request.get("target_reference") or ""),),
                    ),
                )
            return _finalize_composite_rtc(config, path, plan)
        if requests:
            # A request whose verse the OL text cannot serve is reported, not a reason to stop the Run.
            requests, unavailable = _split_ol_requests_by_text(config, plan, requests)
            if unavailable:
                plan["ol_unavailable_requests"] = unavailable
        if not requests:
            return _finalize_composite_rtc(config, path, plan)
        next_stage = "SELECTIVE_OL_ADJUDICATION"
        expected_requests = [dict(item) for item in requests]
        expected_ids = [str(item.get("request_id", "")).upper() for item in requests]
        stage_references = [str(item.get("target_reference", "")).strip() for item in requests]
        predecessor_files = [
            str(value)
            for value in [
                *[
                    _composite_stage_result(config, row)[1]
                    for row in stages
                    if row.get("stage") == "STRUCTURAL_ADJUDICATION"
                ],
                result_path,
            ]
            if value
        ]
    elif stage_name == "SELECTIVE_OL_ADJUDICATION":
        return _finalize_composite_rtc(config, path, plan)
    else:
        raise ValidationError(f"Unsupported composite RTC stage: {stage_name}", code="RUN_PLAN_STATE_INVALID")

    from .act_tasks import create_act_task, stage_record
    result = create_act_task(
        config,
        workflow=str(plan.get("workflow") or "rtc").lower(),
        operation="rtc",
        output_project_id=str(plan["output_project"]),
        contemporary_source_id=str(plan["contemporary_source"]),
        scope_value=str(plan["requested_scope"]),
        grammar_override_id=plan.get("grammar_override_id"),
        auto_partition=True,
        parent_plan_id=str(plan["plan_id"]),
        job_id=str(plan.get("job_id") or plan["job_id"]),
        run_id=str(plan.get("run_id") or plan["run_id"]),
        rtc_stage=next_stage,
        rtc_planner_version=str(
            plan.get("rtc_planner_version") or "SAGE_RTC_SFM_ROUTE_PLANNER_V4"
        ),
        rtc_predecessor_files=predecessor_files,
        expected_ol_request_ids=expected_ids,
        expected_ol_requests=expected_requests,
        rtc_stage_references=stage_references,
        ol_referral_contract=(
            str(plan.get("ol_referral_contract"))
            if plan.get("ol_referral_contract")
            else None
        ),
    )
    new_stage = stage_record(result, next_stage)
    stages.append(new_stage)
    plan["stages"] = stages
    plan["updated_utc"] = __import__("datetime").datetime.now(__import__("datetime").timezone.utc).replace(microsecond=0).isoformat()
    atomic_write_json(path, plan)
    new_state, _, new_continuation = _composite_stage_result(config, new_stage)
    if new_state == "FINALIZED":
        raise ValidationError(
            "New composite RTC stage unexpectedly finalized before execution",
            code="RUN_PLAN_STATE_INVALID",
        )
    assert new_continuation is not None
    return {**new_continuation, "plan_id": plan.get("plan_id"), "plan_path": str(path), "composite_stage": next_stage}


def continue_analysis_plan(config: EcosystemConfig, plan_path: Path) -> dict[str, Any]:
    """Continue a canonical RTC/STC plan or one sealed legacy SAW plan."""
    path = plan_path.expanduser().resolve()
    plan = _load_object(path, "analysis continuation plan")
    job_id = str(plan.get("job_id", "")).strip()
    if not job_id:
        raise ValidationError(
            "Analysis continuation plan is missing canonical Job identity",
            code="RUN_PLAN_STATE_INVALID",
        )
    store = JobStore(config.root, config.settings_path)
    job = store.load_job(job_id)
    workflow = str(plan.get("workflow") or "").strip().lower()
    if not is_analysis_workflow(job.runtime_tool) or workflow != job.runtime_tool:
        raise ValidationError(
            "Analysis continuation plan does not match its owning Job workflow",
            code="RUN_PLAN_STATE_INVALID",
        )
    config = load_ecosystem(store.ensure_runtime_files(job))
    if not plan_is_governed(config.workflow(workflow), path):
        raise ValidationError(
            "Analysis continuation plan must be inside the governed plans directory",
            code="RUN_PLAN_STATE_INVALID",
        )
    if plan.get("plan_type") in {"RTC_COMPOSITE", "SAW_RTC_COMPOSITE"}:
        if plan.get("status") == "FINALIZED":
            plan = _ensure_finalized_report_layout(config, path, plan)
            return {
                "schema_version": "1.0",
                "status": "COMPLETE",
                "plan_id": plan.get("plan_id"),
                "plan_path": str(path),
                "aggregate_path": plan.get("aggregate_path"),
                "report_path": plan.get("report_path"),
                "operator_note_text_path": plan.get("operator_note_text_path"),
                "consolidated_data_path": plan.get("consolidated_data_path"),
            }
        return _continue_rtc_composite(config, path, plan)
    return _continue_partitioned_plan(config, path)


def continue_saw_plan(config: EcosystemConfig, plan_path: Path) -> dict[str, Any]:
    """Compatibility alias for callers that predate canonical RTC/STC identity."""
    return continue_analysis_plan(config, plan_path)
