"""Deterministic publication of finalized STC results for Operators."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Iterable, Mapping

from .act_outputs import (
    _report_label,
    aggregate_execution_routes,
    render_execution_section,
    render_plain_text_from_markdown,
)
from .atomic import atomic_write_json, atomic_write_text
from .errors import ValidationError
from .exception_reports import NOT_ASSESSED, coverage_document, load_not_assessed_result, render_exceptions_section
from .human_output import (
    catalogue_text,
    render_report_language_authority,
    report_language_authority,
)
from .references import parse_analysis_scope, parse_scope
from .registry import EcosystemConfig
from .jobs import JobStore
from .report_authority import (
    authority_header,
    authority_markdown,
    chapter_data_path,
    chapter_note_path,
    chapter_report_path,
    write_job_summary,
)
from .report_translation import ensure_secondary_analysis_report_rendering
from .storage import resolve_persisted_path, storage_layout
from .source_coverage import source_comparison_status, unique_source_text_issues


def _load_object(path: Path, label: str) -> dict[str, Any]:
    """Load one JSON object with a report-specific validation boundary."""
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValidationError(f"Invalid {label}: {exc}", code="REPORT_PUBLICATION_INVALID") from exc
    if not isinstance(value, dict):
        raise ValidationError(f"{label} must contain one JSON object", code="REPORT_PUBLICATION_INVALID")
    return dict(value)


def _chapter(value: str) -> int | None:
    """Return the starting chapter for one canonical Scripture coordinate."""
    try:
        return parse_scope(str(value)).start_chapter
    except ValidationError:
        return None


def _finding_sort_key(row: Mapping[str, Any]) -> tuple[int, int, int, str]:
    """Sort STC findings in canonical chapter/verse order, then by stable identity."""
    try:
        scope = parse_scope(str(row.get("target_reference") or ""))
        return (
            scope.start_chapter or 0,
            scope.start_verse or 0,
            scope.end_verse or scope.start_verse or 0,
            str(row.get("finding_id") or ""),
        )
    except ValidationError:
        return (999, 999, 999, str(row.get("finding_id") or ""))


def _resource_names(
    bindings: Mapping[str, Any],
    declared_names: Mapping[str, Any],
) -> dict[str, str]:
    """Preserve sealed display names while retaining stable Project-ID fallbacks."""
    names: dict[str, str] = {}
    for role, raw_project_id in bindings.items():
        project_id = str(raw_project_id or "").strip()
        if not project_id:
            continue
        names[str(role)] = str(declared_names.get(role) or project_id)
    return names


def _stc_report_markdown(document: Mapping[str, Any]) -> str:
    """Render a human STC report without pretending STC findings are RTC actions."""
    authority = document.get("language_authority")
    primary = str(document.get("report_language") or "en").strip() or "en"
    secondary = ""
    if isinstance(authority, Mapping):
        primary = str(authority.get("primary_language") or primary).strip() or primary
        secondary = str(authority.get("secondary_language") or "").strip()
    renderings = document.get("report_renderings")
    secondary_rows: Mapping[str, Any] = {}
    rendering_status = ""
    if isinstance(renderings, Mapping):
        rendering_status = str(renderings.get("status") or "").upper()
        if isinstance(renderings.get("findings"), Mapping):
            secondary_rows = renderings["findings"]

    bindings = document.get("resource_bindings")
    bindings = bindings if isinstance(bindings, Mapping) else {}
    names = document.get("resource_display_names")
    names = names if isinstance(names, Mapping) else {}
    wip_id = str(bindings.get("WIP") or document.get("output_project") or "WIP")
    wip_name = str(names.get("WIP") or wip_id)
    ol_role = (
        "ORIGINAL_LANGUAGE_GREEK"
        if str(document.get("authority_family") or "").upper() == "GRK"
        else "ORIGINAL_LANGUAGE_HEBREW"
    )
    ol_id = str(bindings.get(ol_role) or document.get("primary_ol_authority") or document.get("authority_family") or "SRC")
    ol_name = str(names.get(ol_role) or ol_id)
    coverage = list(document.get("primary_coverage") or [])
    not_assessed = [str(value) for value in document.get("not_assessed_coverage") or []]
    findings = [dict(row) for row in document.get("findings", []) if isinstance(row, Mapping)]
    findings.sort(key=_finding_sort_key)
    # Coverage is what was assessed; the source-comparison status is reported on its own line.
    coverage_status = coverage_document(coverage, not_assessed, findings_present=bool(findings))
    source_issues = unique_source_text_issues(
        dict(row)
        for row in document.get("source_text_issues", [])
        if isinstance(row, Mapping)
    )
    comparison_status = str(
        document.get("source_comparison_status")
        or source_comparison_status(source_issues)
    )

    lines = [
        "# " + _report_label(document, "report.stc_action_report"),
        "",
        f"- WIP Project: `{wip_name}` (`{wip_id}`)",
        f"- Original-language authority: `{ol_id}`",
        f"- {_report_label(document, 'label.scope')}: `{document.get('scope', '')}`",
        f"- {_report_label(document, 'label.coverage')}: `{coverage_status['status']}` ({len(coverage)} assessed"
        + (f", {len(not_assessed)} not assessed" if not_assessed else "")
        + " coordinates)",
        f"- Source comparison: `{comparison_status}`",
        f"- Report languages: `{primary}`" + (f"; `{secondary}`" if secondary else ""),
    ]
    raw_header = document.get("authority_header")
    if isinstance(raw_header, list) and all(isinstance(value, str) for value in raw_header):
        lines.extend(["", *authority_markdown(raw_header)])
    raw_routes = document.get("execution_routes")
    routes = (
        [dict(row) for row in raw_routes if isinstance(row, Mapping)]
        if isinstance(raw_routes, list)
        else aggregate_execution_routes([document])
    )
    lines.extend(["", *render_execution_section(routes)])
    notice = render_report_language_authority(authority if isinstance(authority, Mapping) else None, markdown=True)
    if notice:
        lines.extend(["", notice])
    # Secondary-language renderings remain assistive; every finding keeps its
    # sealed primary-language wording as the review authority.
    if secondary and rendering_status == "DEGRADED":
        lines.extend(["", f"> **{catalogue_text(primary, 'message.secondary_rendering_unavailable')}**"])
        translated_notice = catalogue_text(secondary, "message.secondary_rendering_unavailable")
        if translated_notice != catalogue_text(primary, "message.secondary_rendering_unavailable"):
            lines.append(f"> **{translated_notice}**")
    exception_section = render_exceptions_section(
        [row for row in document.get("exceptions", []) if isinstance(row, Mapping)], language=primary
    )
    if exception_section:
        lines.extend(["", *exception_section])
    if source_issues:
        lines.extend([
            "",
            "## Structural issues",
            "",
            "These structural coordinate differences did not block STC execution.",
            "",
        ])
        for row in source_issues:
            lines.append(
                f"- `{row.get('reference', '')}` | `{row.get('source_project_id', '')}` | "
                f"`{row.get('code', 'SOURCE_TEXT_ISSUE')}` — {row.get('message', '')}"
            )
    lines.extend(["", "## " + _report_label(document, "report.actionable_findings"), ""])
    if not findings:
        lines.append(_report_label(document, "message.no_actionable_findings"))
    for position, finding in enumerate(findings):
        finding_id = str(finding.get("finding_id") or "STC finding")
        secondary_row = secondary_rows.get(finding_id) if secondary else None
        lines.extend([
            f"### {finding_id} — {finding.get('target_reference', '')}",
            "",
            f"- Category: `{finding.get('category', '')}`",
            f"- Authority: `{ol_id}` (`PRIMARY`)",
            "",
            f"**Summary — {primary}**",
            "",
            str(finding.get("summary") or ""),
            "",
        ])
        if secondary:
            secondary_summary = ""
            if isinstance(secondary_row, Mapping):
                secondary_summary = str(secondary_row.get("issue") or "").strip()
            if not secondary_summary:
                secondary_summary = catalogue_text(
                    secondary,
                    "message.secondary_rendering_unavailable",
                )
            lines.extend([
                f"**Summary — {secondary}**",
                "",
                secondary_summary,
                "",
            ])
        lines.extend([
            f"**{wip_id} evidence**",
            "",
            str(finding.get("wip_evidence") or ""),
            "",
            f"**{ol_id} OL evidence**",
            "",
            str(finding.get("ol_evidence") or ""),
            "",
        ])
        if position != len(findings) - 1:
            lines.extend(["---", ""])
    return "\n".join(lines).rstrip() + "\n"


def publish_stc_reports(
    config: EcosystemConfig,
    *,
    job_id: str,
    run_id: str,
    requested_scope: str,
    results: Iterable[Mapping[str, Any]],
    exceptions: Iterable[Mapping[str, Any]] = (),
    fallback_identity: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Publish one separate STC report bundle per represented Scripture chapter."""
    # Chapter partitioning preserves each finding's originating execution route
    # so deterministic aggregation never substitutes the current recommendation.
    documents = [dict(row) for row in results]
    exception_rows = [dict(row) for row in exceptions]
    if not documents and exception_rows and fallback_identity:
        # Every work unit was not assessed; the plan still owns the report identity.
        documents = [
            {
                "operation": "stc",
                "job_id": job_id,
                "run_id": run_id,
                "primary_coverage": [],
                "findings": [],
                **dict(fallback_identity),
            }
        ]
    if not documents or any(str(row.get("operation") or "").lower() != "stc" for row in documents):
        raise ValidationError(
            "STC report publication requires finalized STC result documents",
            code="REPORT_PUBLICATION_INVALID",
        )
    parsed_scope = parse_analysis_scope(requested_scope)
    book = parsed_scope.book
    identities = {
        (
            str(row.get("job_id") or ""),
            str(row.get("run_id") or ""),
            str(row.get("output_project") or ""),
            str(row.get("primary_ol_authority") or ""),
            str(row.get("authority_family") or "").upper(),
        )
        for row in documents
    }
    if len(identities) != 1:
        raise ValidationError(
            "STC report results do not share one governed Job/Run/resource identity",
            code="REPORT_PUBLICATION_INVALID",
        )
    result_job, result_run, output_project, ol_authority, family = next(iter(identities))
    if result_job != job_id or result_run != run_id or family not in {"GRK", "HEB"}:
        raise ValidationError(
            "STC report identity differs from its governed publication request",
            code="REPORT_PUBLICATION_INVALID",
        )
    store = JobStore(config.root, config.settings_path)
    job = store.load_job(job_id)
    if job.runtime_tool not in {"stc", "saw"} or job.bindings.get("wip") != output_project:
        raise ValidationError("STC report identity differs from its owning Job", code="REPORT_PUBLICATION_INVALID")
    run = store.load_run(job, run_id)
    if run.operation != "stc":
        raise ValidationError("STC report is not owned by an STC Run", code="REPORT_PUBLICATION_INVALID")

    coverage = [str(value) for row in documents for value in row.get("primary_coverage", [])]
    not_assessed = [str(value) for row in exception_rows for value in row.get("coordinates", [])]
    chapters = sorted(
        {chapter for value in [*coverage, *not_assessed] if (chapter := _chapter(value)) is not None}
    )
    if not chapters:
        raise ValidationError(
            "STC report publication has no canonical chapter coverage",
            code="REPORT_PUBLICATION_INVALID",
        )
    all_findings = [
        {
            **dict(value),
            **(
                {"execution_route": dict(row["execution_route"])}
                if isinstance(row.get("execution_route"), Mapping)
                else {}
            ),
        }
        for row in documents
        for value in row.get("findings", [])
        if isinstance(value, Mapping)
    ]
    finding_ids = [str(row.get("finding_id") or "") for row in all_findings]
    if not all(finding_ids) or len(finding_ids) != len(set(finding_ids)):
        raise ValidationError(
            "STC report publication received duplicate or missing finding identity",
            code="REPORT_PUBLICATION_INVALID",
        )
    all_source_issues = unique_source_text_issues(
        dict(value)
        for row in documents
        for value in row.get("source_text_issues", [])
        if isinstance(value, Mapping)
    )

    layout = storage_layout(config.root)
    report_root = layout.reports_root / job_id / book
    report_root.mkdir(parents=True, exist_ok=True)
    authority = report_language_authority(
        config.human_output.logs_and_reports,
        operator_language=config.human_output.operator_language,
    )
    report_paths: list[str] = []
    note_paths: list[str] = []
    data_paths: list[str] = []
    for chapter in chapters:
        chapter_coverage = [value for value in coverage if _chapter(value) == chapter]
        chapter_findings = [row for row in all_findings if _chapter(str(row.get("target_reference") or "")) == chapter]
        chapter_source_issues = [
            row
            for row in all_source_issues
            if _chapter(str(row.get("reference") or row.get("scope") or "")) == chapter
        ]
        first = next(
            (row for row in documents if any(_chapter(str(value)) == chapter for value in row.get("primary_coverage", []))),
            documents[0],
        )
        chapter_not_assessed = [value for value in not_assessed if _chapter(value) == chapter]
        chapter_exceptions = [
            row for row in exception_rows
            if any(_chapter(str(value)) == chapter for value in row.get("coordinates", []))
        ]
        bindings = dict(first.get("resource_bindings") or {})
        ol_role = "ORIGINAL_LANGUAGE_GREEK" if family == "GRK" else "ORIGINAL_LANGUAGE_HEBREW"
        bindings.setdefault("WIP", output_project)
        bindings.setdefault(ol_role, ol_authority)
        projected_findings = [
            {
                **row,
                "issue": str(row.get("summary") or ""),
                "required_action": "",
                "evidence_ids": ["WIP", ol_role],
            }
            for row in chapter_findings
        ]
        document: dict[str, Any] = {
            "schema_version": "1.0",
            "operation": "stc",
            "job_id": job_id,
            "run_id": run_id,
            "scope": f"{book} {chapter}",
            "output_project": output_project,
            "primary_ol_authority": ol_authority,
            "authority_family": family,
            "authority_role": "PRIMARY",
            "report_language": str(first.get("report_language") or config.human_output.operator_language),
            "resource_bindings": bindings,
            "resource_display_names": _resource_names(
                bindings,
                dict(first.get("resource_display_names") or {}),
            ),
            "primary_coverage": chapter_coverage,
            "not_assessed_coverage": chapter_not_assessed,
            "exceptions": chapter_exceptions,
            "source_comparison_status": source_comparison_status(chapter_source_issues),
            "source_text_issues": chapter_source_issues,
            "finding_count": len(projected_findings),
            "findings": projected_findings,
            "execution_routes": aggregate_execution_routes(
                [
                    row
                    for row in documents
                    if any(
                        _chapter(str(value)) == chapter
                        for value in row.get("primary_coverage", [])
                    )
                ]
            ),
        }
        document["authority_header"] = list(
            authority_header(
                job,
                run,
                family=family,
                fingerprints=dict(first.get("resource_fingerprints") or {}),
            )
        )
        if authority:
            document["language_authority"] = authority
        report_path = chapter_report_path(layout.reports_root, job, run, book, chapter)
        note_path = chapter_note_path(layout.reports_root, job, run, book, chapter)
        data_path = chapter_data_path(job, run, book, chapter)
        report_path.parent.mkdir(parents=True, exist_ok=True)
        data_path.parent.mkdir(parents=True, exist_ok=True)
        document = ensure_secondary_analysis_report_rendering(config.root, report_path, document)
        markdown = _stc_report_markdown(document)
        atomic_write_text(report_path, markdown)
        atomic_write_text(note_path, render_plain_text_from_markdown(markdown))
        atomic_write_json(data_path, document)
        report_paths.append(str(report_path))
        note_paths.append(str(note_path))
        data_paths.append(str(data_path))
    summary_path = write_job_summary(
        layout.reports_root,
        job,
        report_paths=[Path(value) for value in report_paths],
    )
    return {
        "report_directory": str(report_root),
        "report_paths": report_paths,
        "operator_note_text_paths": note_paths,
        "consolidated_data_paths": data_paths,
        "report_path": report_paths[0],
        "operator_note_text_path": note_paths[0],
        "consolidated_data_path": data_paths[0],
        "job_summary_path": str(summary_path),
    }


def publish_stc_task_reports(config: EcosystemConfig, manifest_path: Path) -> dict[str, Any]:
    """Publish or regenerate the report for an already-finalized standalone STC task."""
    manifest = _load_object(manifest_path, "STC task manifest")
    submission = _load_object(manifest_path.parent / "validation" / "submission.json", "STC submission")
    if submission.get("status") == NOT_ASSESSED:
        # A standalone unit that could not be assessed still publishes a report that says so.
        return publish_stc_reports(
            config,
            job_id=str(manifest.get("job_id") or ""),
            run_id=str(manifest.get("run_id") or ""),
            requested_scope=str(manifest.get("scope") or ""),
            results=[],
            exceptions=[dict(load_not_assessed_result(manifest_path)["exception"])],
            fallback_identity={
                "output_project": manifest.get("output_project"),
                "primary_ol_authority": manifest.get("primary_ol_authority"),
                "authority_family": dict((manifest.get("original_language_sources") or [{}])[0]).get(
                    "authority_family"
                ),
            },
        )
    normalized = _load_object(manifest_path.parent / "validation" / "normalized-findings.json", "STC normalized findings")
    return publish_stc_reports(
        config,
        job_id=str(manifest.get("job_id") or ""),
        run_id=str(manifest.get("run_id") or ""),
        requested_scope=str(manifest.get("scope") or ""),
        results=[normalized],
    )


def publish_stc_plan_reports(
    config: EcosystemConfig,
    plan_path: Path,
    plan: Mapping[str, Any],
) -> dict[str, Any]:
    """Publish or regenerate reports for an already-finalized partitioned STC plan."""
    results: list[dict[str, Any]] = []
    exception_rows: list[dict[str, Any]] = []
    for unit in plan.get("work_units", []):
        if not isinstance(unit, Mapping):
            raise ValidationError("STC report plan contains an invalid work unit", code="REPORT_PUBLICATION_INVALID")
        manifest = resolve_persisted_path(
            config.root,
            str(unit.get("manifest_path") or ""),
            "STC report work-unit manifest",
        )
        if _load_object(manifest.parent / "validation" / "submission.json", "STC submission").get("status") == NOT_ASSESSED:
            exception_rows.append(dict(load_not_assessed_result(manifest)["exception"]))
            continue
        results.append(_load_object(manifest.parent / "validation" / "normalized-findings.json", "STC normalized findings"))
    return publish_stc_reports(
        config,
        job_id=str(plan.get("job_id") or ""),
        run_id=str(plan.get("run_id") or ""),
        requested_scope=str(plan.get("requested_scope") or ""),
        exceptions=exception_rows,
        fallback_identity={
            "output_project": plan.get("output_project"),
            "primary_ol_authority": plan.get("primary_ol_authority"),
            "authority_family": plan.get("authority_family"),
        },
        results=results,
    )
