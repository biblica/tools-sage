"""One effective-scope decision: text with compile defects is left out instead of blocking a Run.

RTC and STC decide once, at plan time, which parts of the requested scope can be analyzed. A defect
located to verses (a duplicate or out-of-order verse, for example) leaves out only those verses; a defect
located only to a chapter (a USFM parser error) leaves out that chapter (PO 2026-12-03: only the affected
verses where they are known). What is left out is later reported NOT_ASSESSED; the rest becomes the Run's
scope, so every later readiness check (task creation, approved-plan revalidation, Run preview) compiles a
scope that is already clean. A defect that cannot be tied to a chapter still blocks. A verse-level defect
that persists once its verses are left out is escalated to its chapter.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Sequence

from .references import AnalysisScope, ScriptureScope, analysis_scope_portions, parse_analysis_scope, parse_scope
from .registry import EcosystemConfig, ProjectSpec
from .scripture import compile_project_scope, issue_chapters, issue_verses
from .vrs import VerseRef
from .work_units import EvidenceRecord

SCOPE_CHAPTER_COMPILE_DEFECT = "SCOPE_CHAPTER_COMPILE_DEFECT"
SCOPE_VERSE_COMPILE_DEFECT = "SCOPE_VERSE_COMPILE_DEFECT"
# Excluding text can only remove issues; a few rounds cover issues that appear only once a range narrows
# (a cut verse bridge, for example) and verse defects escalated to their chapter.
_MAX_ROUNDS = 4
# Defects whose reach is not bounded by the verse they are reported at.
_CHAPTER_ONLY_CODES = frozenset({"USFM_PARSER_ERROR"})


@dataclass(frozen=True)
class ScopeDecision:
    """What the requested scope becomes once verses and chapters with located compile defects are left out."""

    requested: AnalysisScope
    effective: AnalysisScope | None
    excluded: tuple[dict[str, Any], ...] = ()
    unlocalized: tuple[dict[str, Any], ...] = ()

    @property
    def blocked(self) -> bool:
        """Return whether the scope must still be refused as a whole."""
        return self.effective is None or bool(self.unlocalized)

    @property
    def narrowed(self) -> bool:
        """Return whether verses or chapters were left out and the rest can still run."""
        return not self.blocked and bool(self.excluded)


def _chapter_bounds(compiled: dict[str, Any], book: str) -> tuple[dict[int, int], int]:
    """Return per-chapter last verses from the effective VRS and the book's last chapter."""
    chapter_max = {
        int(chapter): int(maximum)
        for chapter, maximum in dict(dict(compiled.get("effective_vrs") or {}).get("chapter_max") or {})
        .get(book, {})
        .items()
    }
    present = {
        int(chapter)
        for entry in compiled.get("files") or []
        if str(entry.get("book") or "") == book
        for chapter in entry.get("chapters_present") or []
    }
    return chapter_max, max(set(chapter_max) | present, default=0)


def _carve(
    portion: ScriptureScope,
    excluded: set[int],
    chapter_max: dict[int, int],
    last_chapter: int,
) -> list[ScriptureScope] | None:
    """Split one portion around excluded chapters; None when a needed chapter end is unknown."""
    book = portion.book
    if portion.start_chapter is None:
        start_chapter, end_chapter = 1, last_chapter
    else:
        start_chapter = portion.start_chapter
        end_chapter = portion.end_chapter or portion.start_chapter
    if not excluded.intersection(range(start_chapter, end_chapter + 1)):
        return [portion]
    verse_bounded = portion.start_verse is not None
    runs: list[tuple[int, int]] = []
    for chapter in range(start_chapter, end_chapter + 1):
        if chapter in excluded:
            continue
        if runs and runs[-1][1] == chapter - 1:
            runs[-1] = (runs[-1][0], chapter)
        else:
            runs.append((chapter, chapter))
    pieces: list[ScriptureScope] = []
    for first, last in runs:
        if not verse_bounded or (first != start_chapter and last != end_chapter):
            pieces.append(ScriptureScope(book=book, start_chapter=first, end_chapter=last))
            continue
        first_verse = portion.start_verse if first == start_chapter else 1
        last_verse = (portion.end_verse or portion.start_verse) if last == end_chapter else chapter_max.get(last)
        if first_verse is None or last_verse is None:
            return None
        pieces.append(
            ScriptureScope(
                book=book,
                start_chapter=first,
                start_verse=first_verse,
                end_chapter=last,
                end_verse=last_verse,
            )
        )
    return pieces


def _carve_verses(
    portion: ScriptureScope,
    chapters: set[int],
    verses: set[tuple[int, int]],
    chapter_max: dict[int, int],
    last_chapter: int,
) -> list[ScriptureScope] | None:
    """Split one portion around excluded chapters and verses; None when a needed chapter end is unknown."""
    book = portion.book
    if portion.start_chapter is None:
        start_chapter, end_chapter = 1, last_chapter
    else:
        start_chapter = portion.start_chapter
        end_chapter = portion.end_chapter or portion.start_chapter
    if not any(start_chapter <= chapter <= end_chapter for chapter, _ in verses):
        return _carve(portion, chapters, chapter_max, last_chapter)
    verse_bounded = portion.start_verse is not None
    runs: list[list[tuple[int, int]]] = []
    previous: tuple[int, int] | None = None
    for chapter in range(start_chapter, end_chapter + 1):
        maximum = chapter_max.get(chapter)
        if maximum is None:
            if chapter in chapters:
                previous = None
                continue
            return None
        if chapter in chapters:
            previous = None
            continue
        first = portion.start_verse if verse_bounded and chapter == start_chapter else 1
        last = (portion.end_verse or portion.start_verse) if verse_bounded and chapter == end_chapter else maximum
        for verse in range(int(first or 1), int(last or maximum) + 1):
            if (chapter, verse) in verses:
                previous = None
                continue
            contiguous = previous is not None and (
                (previous[0] == chapter and previous[1] == verse - 1)
                or (previous[0] == chapter - 1 and verse == 1 and previous[1] == chapter_max.get(previous[0]))
            )
            if contiguous:
                runs[-1][1] = (chapter, verse)
            else:
                runs.append([(chapter, verse), (chapter, verse)])
            previous = (chapter, verse)
    pieces: list[ScriptureScope] = []
    for (first_chapter, first_verse), (last_chapter_run, last_verse) in runs:
        if first_verse == 1 and last_verse == chapter_max.get(last_chapter_run):
            pieces.append(ScriptureScope(book=book, start_chapter=first_chapter, end_chapter=last_chapter_run))
        else:
            pieces.append(
                ScriptureScope(
                    book=book,
                    start_chapter=first_chapter,
                    start_verse=first_verse,
                    end_chapter=last_chapter_run,
                    end_verse=last_verse,
                )
            )
    return pieces


def _without(
    scope: AnalysisScope,
    chapters: set[int],
    verses: set[tuple[int, int]],
    chapter_max: dict[int, int],
    last_chapter: int,
) -> AnalysisScope | None:
    """Return the requested scope minus excluded chapters and verses, or None when nothing (safe) remains."""
    pieces: list[ScriptureScope] = []
    for portion in analysis_scope_portions(scope):
        carved = _carve_verses(portion, chapters, verses, chapter_max, last_chapter)
        if carved is None:
            return None
        pieces.extend(carved)
    if not pieces:
        return None
    return parse_analysis_scope("; ".join(piece.label() for piece in pieces))


def decide_effective_scope(
    config: EcosystemConfig,
    projects: Sequence[tuple[str, ProjectSpec]],
    scope: AnalysisScope,
) -> ScopeDecision:
    """Leave out every verse, or else chapter, a bound project has a located compile defect in.

    ``projects`` lists ``(role, project)`` pairs; the first is the WIP, whose effective VRS gives chapter
    ends. Only blocking ``issues`` count: warnings and VRS advisories never exclude text. Statuses other
    than BLOCKED (for example NOT_GENERATED) are left to the existing readiness checks.
    """
    book = scope.book
    chapters: dict[int, list[dict[str, Any]]] = {}
    verses: dict[tuple[int, int], list[dict[str, Any]]] = {}
    current: AnalysisScope = scope
    bounds: tuple[dict[int, int], int] | None = None
    for _ in range(_MAX_ROUNDS):
        unlocalized: list[dict[str, Any]] = []
        found_chapters: dict[int, list[dict[str, Any]]] = {}
        found_verses: dict[tuple[int, int], list[dict[str, Any]]] = {}
        for index, (role, project) in enumerate(projects):
            compiled = compile_project_scope(config, project, current)
            if index == 0 and bounds is None:
                bounds = _chapter_bounds(compiled, book)
            if compiled.get("status") != "BLOCKED":
                continue
            for issue in compiled.get("issues") or []:
                row = {
                    "role": role,
                    "project_id": project.project_id,
                    "code": str(issue.get("code") or "UNKNOWN"),
                    "reference": str(issue.get("reference") or ""),
                    "message": str(issue.get("message") or ""),
                }
                # A parser error can damage the text after it, so it always leaves out its chapter.
                located = None if row["code"] in _CHAPTER_ONLY_CODES else issue_verses(issue, book)
                if located and not located.intersection(verses):
                    for coordinate in located:
                        found_verses.setdefault(coordinate, []).append(row)
                    continue
                # Chapter-level, or a verse defect still present once its verses were left out.
                issue_chapter_set = (
                    frozenset(chapter for chapter, _ in located) if located else issue_chapters(issue, book)
                )
                if issue_chapter_set is None:
                    unlocalized.append(row)
                    continue
                for chapter in issue_chapter_set:
                    found_chapters.setdefault(chapter, []).append(row)
        if unlocalized:
            return ScopeDecision(scope, None, _excluded_rows(book, chapters, verses), tuple(unlocalized))
        if not found_chapters and not found_verses:
            return ScopeDecision(scope, current, _excluded_rows(book, chapters, verses))
        for chapter, rows in found_chapters.items():
            chapters.setdefault(chapter, []).extend(rows)
        for coordinate, rows in found_verses.items():
            verses.setdefault(coordinate, []).extend(rows)
        # A chapter left out whole absorbs its verse exclusions (and their reasons).
        for coordinate in [item for item in verses if item[0] in chapters]:
            for row in verses.pop(coordinate):
                if row not in chapters[coordinate[0]]:
                    chapters[coordinate[0]].append(row)
        assert bounds is not None
        narrowed = _without(scope, set(chapters), set(verses), *bounds)
        if narrowed is None:
            return ScopeDecision(scope, None, _excluded_rows(book, chapters, verses))
        current = narrowed
    return ScopeDecision(
        scope,
        None,
        _excluded_rows(book, chapters, verses),
        ({"code": "SCOPE_DECISION_UNSTABLE", "reference": scope.label(),
          "message": "Compile defects kept appearing after text was left out."},),
    )


def _excluded_rows(
    book: str,
    chapters: dict[int, list[dict[str, Any]]],
    verses: dict[tuple[int, int], list[dict[str, Any]]],
) -> tuple[dict[str, Any], ...]:
    """Render the left-out text as plan rows: one per chapter, one per run of adjacent verses."""
    rows: list[tuple[tuple[int, int], dict[str, Any]]] = []
    for chapter, issues in chapters.items():
        rows.append(((chapter, 0), _row(f"{book} {chapter}", SCOPE_CHAPTER_COMPILE_DEFECT, issues)))
    run: list[tuple[int, int]] = []
    for coordinate in sorted(verses) + [(-1, -1)]:
        if run and (coordinate[0] != run[-1][0] or coordinate[1] != run[-1][1] + 1):
            chapter, first, last = run[0][0], run[0][1], run[-1][1]
            label = f"{book} {chapter}:{first}" + (f"-{last}" if last != first else "")
            issues: list[dict[str, Any]] = []
            for item in run:
                issues.extend(row for row in verses[item] if row not in issues)
            rows.append((run[0], _row(label, SCOPE_VERSE_COMPILE_DEFECT, issues)))
            run = []
        if coordinate != (-1, -1):
            run.append(coordinate)
    return tuple(row for _, row in sorted(rows, key=lambda item: item[0]))


def _row(label: str, code: str, issues: list[dict[str, Any]]) -> dict[str, Any]:
    """Return one left-out portion row with its first reason stated."""
    first = issues[0]
    return {
        "scope": label,
        "code": code,
        "issues": issues,
        "message": (
            f"{label} was left out because {first['role']} {first['project_id']} has a compile defect "
            f"there ({first['code']}: {first['message']}); it was not assessed."
        ),
    }


def without_excluded_chapters(
    records: Iterable[EvidenceRecord],
    excluded: Iterable[Mapping[str, Any]],
) -> tuple[EvidenceRecord, ...]:
    """Drop records of left-out chapters and verses, so defective text is never routed as boundary context."""
    portions = [parse_scope(str(row.get("scope") or "")) for row in excluded if str(row.get("scope") or "").strip()]
    if not portions:
        return tuple(records)
    return tuple(
        record
        for record in records
        if not any(
            portion.contains(VerseRef(record.book, record.chapter, verse))
            for portion in portions
            for verse in range(record.verse_start, record.verse_end + 1)
        )
    )
