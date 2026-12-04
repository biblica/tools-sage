"""Project discovery, strict USFM validation, USJ caching, and VRS checks."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Mapping

from .atomic import atomic_write_json
from .canon import PERIPHERAL_BOOKS, resolve_expected_books
from .errors import ValidationError
from .hashing import sha256_bytes, sha256_file, sha256_paths
from .registry import EcosystemConfig, ProjectSpec
from .paratext_filenames import peek_book_code as _peek_book_code, select_scripture_files
from .sections import section_index_from_usj
from .structure_policy import load_structure_policy
from .usj import USJ_COMPILER, compile_usfm_file, compile_usfm_text, parse_usj_units
from .vrs import VerseRef, VersificationSchema, parse_vrs_file
from .versification_service import VersificationService
from .references import AnalysisScope, BOOK_ORDER, ScriptureScope, analysis_scope_portions

def discover_usfm_files(
    project_root: Path,
    *,
    books: set[str] | frozenset[str] | None = None,
) -> list[Path]:
    """Return top-level Paratext Scripture files, optionally for selected books.

    Scope-limited discovery reads only each file's ASCII ``\\id`` prefix. The
    selected book is still decoded and validated strictly when compiled.
    """
    files, _ = select_scripture_files(project_root, books=books)
    return files


def discover_book_ids(project_root: Path) -> dict[str, Path]:
    """Return discovered top-level USFM book IDs and their source files."""
    result: dict[str, Path] = {}
    for path in discover_usfm_files(project_root):
        book = _peek_book_code(path)
        if book is not None and book not in result:
            result[book] = path
    return result




VERSIFICATION_ADVISORY_CODES = frozenset({
    "EXCLUDED_COORDINATE_PRESENT",
    "COORDINATE_OUTSIDE_VRS",
    "EXPECTED_CHAPTER_MISSING",
    "EXPECTED_COORDINATE_MISSING",
})


def is_default_vrs_compatible_issue(
    config: EcosystemConfig,
    project: ProjectSpec,
    issue: dict[str, str],
) -> bool:
    """Return whether a VRS defect is explained by SAGE's default ENG/KJV scheme.

    SAGE's canonical VRS (org.vrs) is the mapping target, not the default numbering
    assumed for an undeclared translation Project.  A coordinate discrepancy is
    advisory for read-only analysis only when the same coordinate state is valid under the
    configured default VRS.  Genuine missing Scripture under the default remains
    blocking.
    """
    code = str(issue.get("code") or "").upper()
    if code not in VERSIFICATION_ADVISORY_CODES:
        return False
    default_name = config.default_versification
    default_path = config.base_vrs_files.get(default_name.casefold())
    if default_path is None or not default_path.is_file():
        return False
    default_schema = VersificationService(config).base_schema(default_name)
    reference = str(issue.get("reference") or "").strip().upper()
    match = re.fullmatch(r"([1-4]?[A-Z0-9]{2,3})\s+(\d+)(?::(\d+))?", reference)
    if not match:
        return False
    book = match.group(1)
    chapter = int(match.group(2))
    verse_text = match.group(3)
    maximum = default_schema.chapter_limit(book, chapter)
    if verse_text is None:
        return code == "EXPECTED_CHAPTER_MISSING" and maximum is None
    verse = int(verse_text)
    ref = VerseRef(book, chapter, verse)
    expected_by_default = maximum is not None and 1 <= verse <= maximum and ref not in default_schema.exclusions
    if code in {"EXPECTED_COORDINATE_MISSING", "EXPECTED_CHAPTER_MISSING"}:
        return not expected_by_default
    if code in {"COORDINATE_OUTSIDE_VRS", "EXCLUDED_COORDINATE_PRESENT"}:
        return expected_by_default
    return False

_CHAPTER_LINE_RE = re.compile(r"\s*\\c\s+(\d+)")


def parser_errors_for_chapters(text: str, name: str, chapters: set[int] | frozenset[int]) -> list[str]:
    """Compile the book header plus only the given chapters and return their parser errors."""
    kept: list[str] = []
    current: int | None = None
    for line in text.splitlines(keepends=True):
        match = _CHAPTER_LINE_RE.match(line)
        if match:
            current = int(match.group(1))
        if current is None or current in chapters:
            kept.append(line)
    return list(dict(compile_usfm_text("".join(kept), name).get("sage") or {}).get("errors", []))


def _localize_parser_issues(issues: list[dict[str, str]], source: Path, book: str) -> list[dict[str, str]]:
    """File each critical parser error under the chapters that reproduce it on their own.

    An error no single chapter reproduces, or one every chapter reproduces (a defect in the book
    header), keeps its book reference and so still blocks every scope in the book.
    """
    text = source.read_bytes().decode("utf-8-sig")
    chapters = sorted({
        int(match.group(1))
        for line in text.splitlines()
        if (match := _CHAPTER_LINE_RE.match(line))
    })
    by_chapter = {chapter: set(parser_errors_for_chapters(text, source.name, {chapter})) for chapter in chapters}
    localized: list[dict[str, str]] = []
    seen: set[tuple[str, str, str]] = set()
    for issue in issues:
        rows = [issue]
        if issue.get("code") == "USFM_PARSER_ERROR":
            found = [chapter for chapter, errors in by_chapter.items() if issue.get("message") in errors]
            if found and len(found) < len(by_chapter):
                rows = [{**issue, "reference": f"{book} {chapter}"} for chapter in found]
        for row in rows:
            key = (str(row.get("code")), str(row.get("reference")), str(row.get("message")))
            if key not in seen:
                seen.add(key)
                localized.append(row)
    return localized


def _critical_parser_error(value: str) -> bool:
    """Return the first parser condition that makes bounded Scripture use unsafe."""
    return value.startswith(("UNCLOSED_", "UNEXPECTED_", "INVALID_", "MISSING_BOOK_ID")) or any(
        token in value for token in (":UNCLOSED_", ":UNEXPECTED_", ":INVALID_")
    )


def validate_usj_document(
    usj: dict[str, Any],
    schema: VersificationSchema,
    *,
    coverage_policy: str,
) -> dict[str, Any]:
    """Validate one compiled book against marker order and effective VRS."""
    # Check structural order before VRS reconciliation so malformed content cannot mimic missing coordinates.
    units = parse_usj_units(usj)
    book = str(usj.get("sage", {}).get("book_code", "UNK"))
    issues: list[dict[str, str]] = []
    warnings: list[dict[str, str]] = []
    parser_errors = list(usj.get("sage", {}).get("errors", []))
    for parser_error in parser_errors:
        target = issues if _critical_parser_error(parser_error) else warnings
        target.append(
            {
                "code": "USFM_PARSER_ERROR" if target is issues else "USFM_PARSER_WARNING",
                "reference": book,
                "message": parser_error,
            }
        )

    seen_ranges: set[tuple[int, int, int]] = set()
    actual_refs: set[VerseRef] = set()
    last_by_chapter: dict[int, tuple[int, int]] = {}
    empty_units = 0
    note_only_units = 0
    for unit in units:
        chapter = int(unit["chapter"])
        start = int(unit["verse_start"])
        end = int(unit["verse_end"])
        key = (chapter, start, end)
        label = f"{book} {chapter}:{start}" + (f"-{end}" if end != start else "")
        if key in seen_ranges:
            issues.append(
                {
                    "code": "DUPLICATE_VERSE_RANGE",
                    "reference": label,
                    "message": "Duplicate verse marker or bridge.",
                }
            )
        seen_ranges.add(key)
        prior = last_by_chapter.get(chapter)
        if prior and start <= prior[1]:
            issues.append(
                {
                    "code": "OVERLAPPING_OR_OUT_OF_ORDER_RANGE",
                    "reference": label,
                    "message": f"Verse range follows or overlaps {book} {chapter}:{prior[0]}-{prior[1]}.",
                }
            )
        last_by_chapter[chapter] = (start, end)
        body = str(unit.get("body_text_exact", unit.get("body_text", ""))).strip()
        raw = str(unit.get("raw_usfm", ""))
        if not body:
            empty_units += 1
            note_only = any(marker in raw for marker in ("\\f ", "\\f+", "\\x ", "\\x+"))
            if note_only:
                note_only_units += 1
                warnings.append(
                    {
                        "code": "PRESENT_NOTE_ONLY",
                        "reference": label,
                        "message": "Verse coordinate contains note material but no visible body text.",
                    }
                )
            else:
                warnings.append(
                    {
                        "code": "EMPTY_VISIBLE_BODY",
                        "reference": label,
                        "message": "Verse coordinate has no visible body text.",
                    }
                )
        for verse in range(start, end + 1):
            ref = VerseRef(book, chapter, verse)
            actual_refs.add(ref)
            if ref in schema.exclusions:
                warnings.append(
                    {
                        "code": "EXCLUDED_COORDINATE_PRESENT",
                        "reference": ref.label(),
                        "message": "Coordinate is excluded by the effective project VRS but is present in USFM.",
                    }
                )
            maximum = schema.chapter_limit(book, chapter)
            if maximum is not None and verse > maximum and verse != 0:
                warnings.append(
                    {
                        "code": "COORDINATE_OUTSIDE_VRS",
                        "reference": ref.label(),
                        "message": f"Coordinate exceeds configured chapter maximum {maximum}.",
                    }
                )

    chapters_present = sorted({ref.chapter for ref in actual_refs})
    schema_chapters = sorted(schema.chapter_max.get(book, {}))
    if coverage_policy == "CONFIGURED_BOOKS_COMPLETE" and schema_chapters:
        for chapter in sorted(set(schema_chapters) - set(chapters_present)):
            warnings.append(
                {
                    "code": "EXPECTED_CHAPTER_MISSING",
                    "reference": f"{book} {chapter}",
                    "message": "Chapter is defined by the effective VRS but absent from the project book file.",
                }
            )
    selected_chapters = schema_chapters if coverage_policy == "CONFIGURED_BOOKS_COMPLETE" else chapters_present
    for chapter in selected_chapters:
        maximum = schema.chapter_limit(book, chapter)
        if maximum is None:
            continue
        expected = {
            VerseRef(book, chapter, verse)
            for verse in range(1, maximum + 1)
            if VerseRef(book, chapter, verse) not in schema.exclusions
        }
        for missing in sorted(expected - actual_refs):
            warnings.append(
                {
                    "code": "EXPECTED_COORDINATE_MISSING",
                    "reference": missing.label(),
                    "message": "Coordinate is expected by the effective VRS and is not covered by a verse marker or bridge.",
                }
            )
    if book in {"", "UNK"}:
        issues.append(
            {
                "code": "BOOK_ID_MISSING",
                "reference": "",
                "message": "Valid USFM \\id marker not found.",
            }
        )
    if not units:
        issues.append(
            {
                "code": "NO_VERSE_UNITS",
                "reference": book,
                "message": "No verse units were compiled.",
            }
        )
    return {
        "book": book,
        "verse_units": len(units),
        "atomic_coordinates": len(actual_refs),
        "chapters_present": chapters_present,
        "empty_visible_body_units": empty_units,
        "note_only_units": note_only_units,
        "issues": issues,
        "warnings": warnings,
        "status": "BLOCKED" if issues else ("READY_WITH_WARNINGS" if warnings else "READY"),
    }


_CHAPTER_REFERENCE_RE = re.compile(r"^\S+\s+(\d+):")


def incomplete_chapters(validation: Mapping[str, Any]) -> tuple[int, ...]:
    """Return chapters containing at least one empty-visible-body verse.

    Distinct from a MISSING coordinate (absent from the file entirely -- see
    EXPECTED_COORDINATE_MISSING/EXPECTED_CHAPTER_MISSING) and a DOUBTFUL/
    excluded reading (never expected in the first place per the effective
    VRS's exclusions, so it never produces this warning): this is a verse
    marker that exists with no real body text behind it. Conservative by
    design -- even one such verse disqualifies its whole containing chapter
    as a usable portion.
    """
    disqualified: set[int] = set()
    for warning in validation.get("warnings") or ():
        if warning.get("code") != "EMPTY_VISIBLE_BODY":
            continue
        match = _CHAPTER_REFERENCE_RE.match(str(warning.get("reference") or ""))
        if match:
            disqualified.add(int(match.group(1)))
    return tuple(sorted(disqualified))


def complete_chapters(validation: Mapping[str, Any]) -> tuple[int, ...]:
    """Return the subset of chapters_present with no empty-visible-body verse -- the real, usable portions."""
    disqualified = set(incomplete_chapters(validation))
    return tuple(
        chapter for chapter in validation.get("chapters_present") or ()
        if chapter not in disqualified
    )


def _resolve_import_time_base_vrs(project_path: Path, base_vrs_file: str, config: EcosystemConfig) -> Path:
    """Resolve the base VRS file for a Project not yet wired into ecosystem.yml.

    Deliberately narrower than resolve_project_vrs_paths/load_project_vrs:
    it uses only the base VRS, never a project-local custom.vrs override,
    because this runs at import time, before any Job/role binding gives the
    Project a resolved ProjectSpec. The full effective VRS (including any
    custom override) is still validated later through the existing
    task-execution pipeline once the Project has one.
    """
    wanted = base_vrs_file.casefold()
    if project_path.is_dir():
        for candidate in project_path.iterdir():
            if candidate.is_file() and not candidate.is_symlink() and candidate.name.casefold() == wanted:
                return candidate
    configured = config.base_vrs_files.get(wanted)
    if configured is None:
        raise ValidationError(f"Base VRS file not found: {base_vrs_file}", code="BASE_VRS_FILE_NOT_FOUND")
    return configured


def detect_incomplete_portions(
    *, project_path: Path, base_vrs_file: str, config: EcosystemConfig,
) -> dict[str, dict[str, tuple[int, ...]]]:
    """Detect real per-book complete/incomplete chapter coverage at Project import time.

    Runs before the Project is wired into ecosystem.yml, using only the base
    VRS (see _resolve_import_time_base_vrs). Returns one entry per detected
    book file: {"complete": (...), "incomplete": (...)} chapter numbers. A
    book with no complete chapters at all has real, unusable content --
    callers exclude it from scope, they do not block the import over it.
    """
    base_path = _resolve_import_time_base_vrs(project_path, base_vrs_file, config)
    schema = parse_vrs_file(
        base_path, schema_id=base_vrs_file, canonical_id=config.canonical_versification,
        source_label=f"base:{base_path.name}",
    )
    result: dict[str, dict[str, tuple[int, ...]]] = {}
    files, _ = select_scripture_files(project_path)
    for path in files:
        book = _peek_book_code(path)
        if book is None:
            continue
        usj = compile_usfm_file(path)
        validation = validate_usj_document(usj, schema, coverage_policy="PRESENT_CHAPTERS_ONLY")
        result[book] = {
            "complete": complete_chapters(validation),
            "incomplete": incomplete_chapters(validation),
        }
    return result


def _cache_key(source_hash: str, structure_policy_sha256: str) -> str:
    """Build a content-addressed cache key from source, compiler, and effective VRS identity."""
    payload = f"{USJ_COMPILER}\0{structure_policy_sha256}\0{source_hash}"
    return sha256_bytes(payload.encode("utf-8"))[:24]


def _cache_path(
    config: EcosystemConfig,
    project: ProjectSpec,
    source: Path,
    source_hash: str,
    structure_policy_sha256: str,
) -> Path:
    """Return the governed USJ cache path for one content-addressed compilation."""
    key = _cache_key(source_hash, structure_policy_sha256)
    return config.cache_root / "usj" / project.project_id / f"{source.stem}-{key}.usj.json"


def _section_cache_path(
    config: EcosystemConfig,
    project: ProjectSpec,
    source: Path,
    source_hash: str,
    structure_policy_sha256: str,
) -> Path:
    """Return the governed section-index cache path for one compiled book."""
    key = _cache_key(source_hash, structure_policy_sha256)
    return (
        config.cache_root
        / "section-indexes"
        / project.project_id
        / f"{source.stem}-{key}.sections.json"
    )


def compile_project(
    config: EcosystemConfig,
    project: ProjectSpec,
    *,
    books: set[str] | frozenset[str] | None = None,
) -> dict[str, Any]:
    """Compile and validate declared Project content or a selected book set."""
    # Validate and cache books independently so one failed book cannot contaminate another result.
    if not project.enabled:
        return {
            "project_id": project.project_id,
            "path": str(project.path),
            "status": "NOT_APPLICABLE",
            "issues": [],
            "warnings": [],
            "files": [],
        }

    requested_books = frozenset(book.upper() for book in (books or ()))
    declared_books = frozenset(resolve_expected_books(project.scope))
    selected_books = requested_books if books is not None else declared_books
    try:
        all_files, filename_validation = select_scripture_files(project.path, validate_ids=False)
        files, _ = select_scripture_files(project.path, books=selected_books)
    except ValidationError as exc:
        return {
            "project_id": project.project_id,
            "path": str(project.path),
            "status": "BLOCKED",
            "issues": [{"code": exc.code, "reference": exc.affected_scope or "",
                        "message": str(exc), **exc.details}],
            "warnings": [],
            "files": [],
        }
    peripheral_books = sorted(
        {
            book
            for path in all_files
            if (book := _peek_book_code(path)) in PERIPHERAL_BOOKS
        }
    )
    ignored_out_of_scope_books = sorted(
        {
            book
            for path in all_files
            if (book := _peek_book_code(path)) is not None
            and book not in declared_books
            and book not in PERIPHERAL_BOOKS
        }
    )
    if project.enabled and not project.path.exists():
        if project.allow_empty:
            return {
                "project_id": project.project_id,
                "path": str(project.path),
                "filename_validation": filename_validation,
                "status": "NOT_GENERATED",
                "generation_state": "NOT_RUN",
                "issues": [],
                "warnings": [],
                "summary": {"files": 0, "books": [], "verse_units": 0, "atomic_coordinates": 0},
                "files": [],
            }
        return {
            "project_id": project.project_id,
            "path": str(project.path),
            "filename_validation": filename_validation,
            "status": "BLOCKED",
            "issues": [
                {
                    "code": "PROJECT_ROOT_MISSING",
                    "reference": "",
                    "message": f"Project root does not exist: {project.path}",
                }
            ],
            "warnings": [],
            "files": [],
        }
    if project.enabled and books is not None and not files:
        return {
            "project_id": project.project_id,
            "path": str(project.path),
            "filename_validation": filename_validation,
            "status": "BLOCKED",
            "issues": [
                {
                    "code": "REQUESTED_BOOKS_MISSING",
                    "reference": ", ".join(sorted(requested_books)),
                    "message": "No top-level USFM files matched the requested book IDs.",
                }
            ],
            "warnings": [],
            "summary": {
                "files": 0,
                "books": [],
                "verse_units": 0,
                "atomic_coordinates": 0,
                "scope_limited": True,
                "requested_books": sorted(requested_books),
            },
            "files": [],
        }
    if project.enabled and not files:
        if project.allow_empty:
            return {
                "project_id": project.project_id,
                "path": str(project.path),
                "filename_validation": filename_validation,
                "status": "NOT_GENERATED",
                "generation_state": "NOT_RUN",
                "issues": [],
                "warnings": [],
                "summary": {"files": 0, "books": [], "verse_units": 0, "atomic_coordinates": 0},
                "files": [],
            }
        return {
            "project_id": project.project_id,
            "path": str(project.path),
            "filename_validation": filename_validation,
            "status": "BLOCKED",
            "issues": [
                {
                    "code": "USFM_FILES_MISSING",
                    "reference": "",
                    "message": "No Scripture files matching the Project filename settings and book scope were found.",
                }
            ],
            "warnings": [],
            "files": [],
        }

    schema = VersificationService(config).project_schema(project)
    structure_policy = load_structure_policy(config.root)
    file_results: list[dict[str, Any]] = []
    project_issues: list[dict[str, str]] = []
    project_warnings: list[dict[str, str]] = []
    seen_books: dict[str, Path] = {}
    undecodable_books: set[str] = set()
    total_verse_units = 0
    total_atomic = 0
    total_sections = 0
    total_poetry_blocks = 0
    total_paragraphs = 0
    for source in files:
        source_hash = sha256_file(source)
        cache_path = _cache_path(
            config,
            project,
            source,
            source_hash,
            structure_policy.effective_sha256,
        )
        try:
            try:
                # A cache that cannot be read is rebuilt from the source (stop policy P5), never fatal.
                cached = json.loads(cache_path.read_text(encoding="utf-8")) if cache_path.exists() else None
            except (OSError, ValueError):
                cached = None
            if isinstance(cached, dict):
                usj = cached
                sage_meta = usj.get("sage", {}) if isinstance(usj.get("sage"), dict) else {}
                if (
                    sage_meta.get("source_sha256") != source_hash
                    or sage_meta.get("compiler") != USJ_COMPILER
                    or sage_meta.get("structure_policy_sha256")
                    != structure_policy.effective_sha256
                ):
                    usj = compile_usfm_file(
                        source,
                        structure_policy=structure_policy,
                    )
                    atomic_write_json(cache_path, usj)
            else:
                usj = compile_usfm_file(
                    source,
                    structure_policy=structure_policy,
                )
                atomic_write_json(cache_path, usj)
        except UnicodeError as exc:
            # An undecodable file is that book's defect, not the Project's; no character is ever substituted.
            undecodable_book = _peek_book_code(source) or ""
            undecodable_books.add(undecodable_book)
            project_issues.append(
                {
                    "code": "INVALID_UTF8",
                    "reference": undecodable_book,
                    "message": f"Invalid UTF-8 or replacement character in {source.name}: {exc}",
                    "file": str(source),
                }
            )
            continue
        except json.JSONDecodeError:
            usj = compile_usfm_file(
                source,
                structure_policy=structure_policy,
            )
            atomic_write_json(cache_path, usj)
        result = validate_usj_document(
            usj,
            schema,
            coverage_policy=project.coverage_policy,
        )
        if any(issue.get("code") == "USFM_PARSER_ERROR" for issue in result["issues"]):
            result["issues"] = _localize_parser_issues(result["issues"], source, str(result["book"]))
        section_cache = _section_cache_path(
            config,
            project,
            source,
            source_hash,
            structure_policy.effective_sha256,
        )
        regenerate_section_cache = True
        if section_cache.exists():
            try:
                cached_section = json.loads(section_cache.read_text(encoding="utf-8"))
                regenerate_section_cache = (
                    cached_section.get("structure_policy", {}).get("sha256")
                    != structure_policy.effective_sha256
                )
            except json.JSONDecodeError:
                regenerate_section_cache = True
        if regenerate_section_cache:
            atomic_write_json(section_cache, section_index_from_usj(usj))
        book = result["book"]
        if book in seen_books:
            result["issues"].append(
                {
                    "code": "DUPLICATE_BOOK_ID",
                    "reference": book,
                    "message": f"Book ID is also supplied by {seen_books[book].name}.",
                }
            )
            result["status"] = "BLOCKED"
        else:
            seen_books[book] = source
        entry = {
            "source": str(source),
            "source_sha256": source_hash,
            "cache": str(cache_path),
            "section_index": str(section_cache),
            **result,
        }
        file_results.append(entry)
        project_issues.extend({**issue, "file": str(source)} for issue in result["issues"])
        project_warnings.extend({**warning, "file": str(source)} for warning in result["warnings"])
        total_verse_units += int(result["verse_units"])
        total_atomic += int(result["atomic_coordinates"])
        section_summary = json.loads(section_cache.read_text(encoding="utf-8")).get("summary", {})
        total_sections += int(section_summary.get("sections", 0))
        total_poetry_blocks += int(section_summary.get("poetry_blocks", 0))
        total_paragraphs += int(section_summary.get("paragraphs", 0))

    resource_files = list(all_files)
    if filename_validation["template"] is not None:
        resource_files.append(Path(filename_validation["settings_file"]))
    resource_hash = sha256_paths(resource_files, relative_to=project.path)
    missing_books = sorted(selected_books - set(seen_books) - undecodable_books)
    project_warnings.extend(
        {
            "code": "PROJECT_BOOK_MISSING",
            "reference": book,
            "message": f"Book {book} has no Scripture file; coverage is incomplete.",
        }
        for book in missing_books
    )
    compiled_files_hash = sha256_paths(files, relative_to=project.path)
    status = "BLOCKED" if project_issues else ("READY_WITH_WARNINGS" if project_warnings else "READY")
    return {
        "project_id": project.project_id,
        "path": str(project.path),
        "language_code": project.language_code,
        "language_profile": project.language_profile,
        "profile_variant": project.profile_variant,
        "kind": project.kind,
        "content_state": project.content_state,
        "roles": list(project.scope.roles),
        "producer": project.producer,
        "coverage_policy": project.coverage_policy,
        "declared_scope": {
            "testament": project.scope.testament,
            "canon": project.scope.canon,
            "expected_books": (
                project.scope.expected_books
                if isinstance(project.scope.expected_books, str)
                else list(project.scope.expected_books)
            ),
            "resolved_expected_books": list(resolve_expected_books(project.scope)),
            "roles": list(project.scope.roles),
            "content_state": project.content_state,
        },
        "status": status,
        "resource_sha256": resource_hash,
        "compiled_files_sha256": compiled_files_hash,
        "filename_validation": filename_validation,
        "effective_vrs": schema.to_dict(),
        "structure_policy": structure_policy.to_dict(),
        "summary": {
            "files": len(file_results),
            "books": sorted(seen_books),
            "missing_books": missing_books,
            "coverage_status": "INCOMPLETE" if missing_books else "COMPLETE",
            "verse_units": total_verse_units,
            "atomic_coordinates": total_atomic,
            "sections": total_sections,
            "poetry_blocks": total_poetry_blocks,
            "paragraphs": total_paragraphs,
            "issues": len(project_issues),
            "warnings": len(project_warnings),
            "peripheral_books": peripheral_books,
            "ignored_out_of_scope_books": ignored_out_of_scope_books,
            "scope_limited": books is not None,
            "requested_books": sorted(requested_books),
        },
        "issues": project_issues,
        "warnings": project_warnings,
        "files": file_results,
    }


_SCOPE_REFERENCE_RE = re.compile(
    r"(?<![A-Z0-9])(?P<book>[1-4]?[A-Z0-9]{2,3})(?:\s+(?P<chapter>\d+)(?::(?P<start>\d+)(?:-(?P<end>\d+))?)?)?(?![A-Z0-9])"
)


def _issue_intersects_scope(issue: dict[str, str], scope: AnalysisScope) -> bool:
    """Return whether one validation issue can affect the requested scope.

    Prefer the most specific canonical Scripture coordinate present anywhere in the
    issue. Parser diagnostics often use a book-only ``reference`` while embedding the
    exact chapter/verse in ``message``; a broad book label must not override that more
    precise coordinate. Issues with no canonical Scripture coordinate remain
    conservatively blocking.
    """
    matches = _issue_coordinates(issue)
    if not matches:
        return True
    for book, chapter, start, end in matches:
        if book != scope.book:
            continue
        if chapter is None:
            return True
        if start is None:
            if any(
                portion.start_chapter is None
                or portion.start_chapter
                <= chapter
                <= (portion.end_chapter or portion.start_chapter)
                for portion in analysis_scope_portions(scope)
            ):
                return True
            continue
        assert end is not None
        if any(scope.contains(VerseRef(scope.book, chapter, verse)) for verse in range(start, end + 1)):
            return True
    return False


def issue_chapters(issue: dict[str, str], book: str) -> frozenset[int] | None:
    """Return the chapters of ``book`` one validation issue is located in.

    ``None`` means the issue cannot be tied to a chapter (no coordinate, or a book-level one), so it
    affects the whole book. An issue located only in other books returns an empty set.
    """
    matches = _issue_coordinates(issue)
    if not matches:
        return None
    own = [match for match in matches if match[0] == book]
    if any(chapter is None for _, chapter, _, _ in own):
        return None
    return frozenset(chapter for _, chapter, _, _ in own if chapter is not None)


def issue_verses(issue: dict[str, str], book: str) -> frozenset[tuple[int, int]] | None:
    """Return the ``(chapter, verse)`` coordinates of ``book`` one validation issue is located in.

    ``None`` means the issue is not located to verses (no coordinate, or only a book or chapter one),
    so the caller falls back to :func:`issue_chapters`. An issue located only in other books returns an
    empty set.
    """
    matches = _issue_coordinates(issue)
    if not matches:
        return None
    own = [match for match in matches if match[0] == book]
    if not own:
        return frozenset()
    if any(start is None for _, _, start, _ in own):
        return None
    return frozenset(
        (chapter, verse)
        for _, chapter, start, end in own
        if chapter is not None and start is not None
        for verse in range(start, (end or start) + 1)
    )


def _issue_coordinates(issue: dict[str, str]) -> list[tuple[str, int | None, int | None, int | None]]:
    """Return the most specific canonical coordinates named anywhere in one issue."""
    matches: list[tuple[int, str, int | None, int | None, int | None]] = []
    for value in (str(issue.get("reference", "")), str(issue.get("message", ""))):
        for match in _SCOPE_REFERENCE_RE.finditer(value.upper()):
            book = match.group("book")
            if book not in BOOK_ORDER:
                continue
            chapter_text = match.group("chapter")
            start_text = match.group("start")
            if chapter_text is None:
                matches.append((1, book, None, None, None))
                continue
            chapter = int(chapter_text)
            if start_text is None:
                matches.append((2, book, chapter, None, None))
                continue
            start = int(start_text)
            end = int(match.group("end") or start)
            matches.append((3, book, chapter, start, end))

    if not matches:
        return []
    specificity = max(item[0] for item in matches)
    return [item[1:] for item in matches if item[0] == specificity]


def compile_project_scope(
    config: EcosystemConfig,
    project: ProjectSpec,
    scope: AnalysisScope,
) -> dict[str, Any]:
    """Compile one requested book and calculate readiness for the exact scope selection.

    Project-wide defects outside the requested scope remain reported in the last
    initialization state, but do not prevent a bounded task from starting.
    """
    result = compile_project(config, project, books={scope.book})
    if result.get("status") in {"NOT_GENERATED", "NOT_APPLICABLE"}:
        return {**result, "scope": scope.label(), "scope_limited": True}
    issues = list(result.get("issues", []))
    warnings = list(result.get("warnings", []))
    in_scope_issues = [item for item in issues if _issue_intersects_scope(item, scope)]
    out_scope_issues = [item for item in issues if item not in in_scope_issues]
    in_scope_warnings = [item for item in warnings if _issue_intersects_scope(item, scope)]
    out_scope_warnings = [item for item in warnings if item not in in_scope_warnings]
    status = "BLOCKED" if in_scope_issues else ("READY_WITH_WARNINGS" if in_scope_warnings else "READY")
    summary = dict(result.get("summary", {}))
    summary.update({
        "scope_limited": True,
        "requested_scope": scope.label(),
        "out_of_scope_issue_count": len(out_scope_issues),
        "out_of_scope_warning_count": len(out_scope_warnings),
    })
    return {
        **result,
        "project_status": result.get("status"),
        "status": status,
        "scope": scope.label(),
        "scope_limited": True,
        "issues": in_scope_issues,
        "warnings": in_scope_warnings,
        "out_of_scope_issues": out_scope_issues,
        "out_of_scope_warnings": out_scope_warnings,
        "summary": summary,
    }
