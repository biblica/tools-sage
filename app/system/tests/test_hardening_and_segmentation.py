"""Bounded TARGET safety, discourse segmentation, and handoff invariants."""

from __future__ import annotations

import importlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from sage.storage import storage_layout
from sage.act_tasks import create_act_task
from sage.bounded_target import (
    drop_verse_blocks,
    expand_unsafe_drops,
    extract_scope_usfm,
    list_target_history,
    merge_bounded_usfm,
    record_target_commit,
    revert_target_scope,
)
from sage.evidence import EvidencePolicy
from sage.evidence_policy import (
    AUTHORIZED_CONTENT_EVIDENCE,
    AUTHORITY_INTERPRETATION_RULES,
    LINGUISTIC_COMPETENCE_RULES,
    PROCESS_CONTROL,
)
from sage.errors import ValidationError
from sage.llm_tasks import _apply_bic_ol_micro_result, _conditional_requests, _micro_scope_reads
from sage.registry import load_ecosystem
from sage.sections import index_usfm_structure
from sage.usj import compile_usfm_text
from sage.work_units import EvidenceRecord
from sage.sfm_slicer import SfmAnalysisRoute, SfmStream, plan_sfm_work_units



def plan_work_units(records, policy, *, unit_prefix, shared=None, context_pool=None, required_spans=()):
    """Exercise the production general SFM slicer with one routed Scripture stream."""
    ordered = tuple(records)
    pool = tuple(context_pool) if context_pool is not None else ordered
    return plan_sfm_work_units(
        ordered, policy, unit_prefix=unit_prefix,
        route=SfmAnalysisRoute(
            route_id="TEST",
            streams=(SfmStream("SCRIPTURE", pool),),
            target_stream_ids=("SCRIPTURE",),
        ),
        context_pool=pool, required_spans=required_spans,
    )


def _initialize_fixture(package_root: Path, root: Path) -> None:
    """Initialize one isolated current fixture through the public controller."""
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
            "workspace",
            "initialize",
        ],
        text=True,
        capture_output=True,
        env=env,
        check=False,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr + result.stdout

def test_missing_end_of_chapter_verse_is_inserted_before_next_chapter(tmp_path: Path) -> None:
    """A bounded insertion must never drift beneath the following chapter marker."""
    before = "\\id MAT Target\n\\c 1\n\\v 1 ONE\n\\c 2\n\\v 1 TWO-ONE\n"
    candidate = "\\id MAT Candidate\n\\c 1\n\\v 2 INSERTED\n"
    after = merge_bounded_usfm(before, candidate, "MAT 1:2")
    assert after.index("\\v 2 INSERTED") < after.index("\\c 2")
    assert extract_scope_usfm(after, "MAT 1:2") == "\\c 1\n\\v 2 INSERTED\n"

    target = tmp_path / "41MAT.SFM"
    target.write_text(after, encoding="utf-8")
    project_root = tmp_path / "job"
    tx_root = tmp_path / "transactions"
    record_target_commit(
        job_root=project_root,
        target_file=target,
        scope_value="MAT 1:2",
        before_text=before,
        after_text=after,
        transaction_id="ZZZZZZZZZZZZ-first",
        task_id="TASK-1",
        run_id="RUN-1",
        created_utc="2026-08-10T20:00:00Z",
    )
    result = revert_target_scope(
        job_root=project_root,
        target_file=target,
        scope_value="MAT 1:2",
        transaction_root=tx_root,
        allowed_roots=(tmp_path,),
    )
    assert result["status"] == "REVERTED"
    restored = target.read_text(encoding="utf-8")
    assert "\\v 2 INSERTED" not in restored
    assert restored == before


def test_scope_in_missing_chapter_creates_the_chapter_in_book_order(tmp_path: Path) -> None:
    """A book generated one scope at a time gains its next chapter instead of stopping."""
    from sage.bounded_target import preflight_bounded_target_commit

    before = "\\id 3JN Target\n\\c 1\n\\p\n\\v 1 ONE\n\\c 3\n\\p\n\\v 1 THREE\n"
    candidate = "\\id 3JN Candidate\n\\c 2\n\\p\n\\v 1 TWO-ONE\n\\v 2-3 TWO-BRIDGE\n"
    preflight = preflight_bounded_target_commit(before, candidate, "3JN 2:1-3")
    assert preflight["status"] == "READY"
    assert preflight["chapters_to_create"] == [2]

    after = merge_bounded_usfm(before, candidate, "3JN 2:1-3")
    assert after.index("\\v 1 ONE") < after.index("\\c 2") < after.index("\\v 1 TWO-ONE") < after.index("\\c 3")
    assert extract_scope_usfm(after, "3JN 2:1-3") == "\\c 2\n\\p\n\\v 1 TWO-ONE\n\\v 2-3 TWO-BRIDGE\n"

    target = tmp_path / "643JN.SFM"
    target.write_text(after, encoding="utf-8")
    entry = record_target_commit(
        job_root=tmp_path / "job",
        target_file=target,
        scope_value="3JN 2:1-3",
        before_text=before,
        after_text=after,
        transaction_id="ZZZZZZZZZZZZ-chapter",
        task_id="TASK-1",
        run_id="RUN-1",
        created_utc="2026-10-21T20:00:00Z",
    )
    assert entry["created_chapters"] == [2]
    revert_target_scope(
        job_root=tmp_path / "job",
        target_file=target,
        scope_value="3JN 2:1-3",
        transaction_root=tmp_path / "transactions",
        allowed_roots=(tmp_path,),
    )
    assert target.read_text(encoding="utf-8") == before


def test_scope_appends_chapter_after_last_one_and_inserts_bridge_in_existing_chapter() -> None:
    """New chapters go after the last one; a bridge whose verses are all absent is inserted in place."""
    before = "\\id 3JN Target\n\\c 1\n\\p\n\\v 1 ONE\n\\v 4 FOUR\n"
    bridged = merge_bounded_usfm(before, "\\id 3JN\n\\c 1\n\\v 2-3 BRIDGE\n", "3JN 1:2-3")
    assert bridged.index("\\v 1 ONE") < bridged.index("\\v 2-3 BRIDGE") < bridged.index("\\v 4 FOUR")

    appended = merge_bounded_usfm(bridged, "\\id 3JN\n\\c 2\n\\p\n\\v 1 NEXT\n", "3JN 2:1")
    assert appended.rstrip().endswith("\\c 2\n\\p\n\\v 1 NEXT")


def test_revert_of_insertion_into_partly_filled_scope_restores_previous_verses(tmp_path: Path) -> None:
    """Reverting a commit that added verses beside existing ones restores the earlier scope exactly."""
    before = "\\id MAT Target\n\\c 1\n\\v 1 OLD ONE\n\\v 3 THREE\n"
    after = merge_bounded_usfm(before, "\\id MAT\n\\c 1\n\\v 1 NEW ONE\n\\v 2 NEW TWO\n", "MAT 1:1-2")
    target = tmp_path / "41MAT.SFM"
    target.write_text(after, encoding="utf-8")
    record_target_commit(
        job_root=tmp_path / "job",
        target_file=target,
        scope_value="MAT 1:1-2",
        before_text=before,
        after_text=after,
        transaction_id="ZZZZZZZZZZZZ-partial",
        task_id="TASK-1",
        run_id="RUN-1",
        created_utc="2026-10-21T20:00:00Z",
    )
    revert_target_scope(
        job_root=tmp_path / "job",
        target_file=target,
        scope_value="MAT 1:1-2",
        transaction_root=tmp_path / "transactions",
        allowed_roots=(tmp_path,),
    )
    assert target.read_text(encoding="utf-8") == before


def test_target_history_same_second_uses_monotonic_ordering(tmp_path: Path, monkeypatch) -> None:
    """Same-second commits must be ordered by commit time, never transaction-id text."""
    import sage.bounded_target as bounded_target

    times = iter((100, 200))
    monkeypatch.setattr(bounded_target.time, "time_ns", lambda: next(times))
    before = "\\id MAT T\n\\c 1\n\\v 1 A\n"
    middle = "\\id MAT T\n\\c 1\n\\v 1 B\n"
    after = "\\id MAT T\n\\c 1\n\\v 1 C\n"
    target = tmp_path / "41MAT.SFM"
    created = "2026-08-10T20:00:00Z"
    first = record_target_commit(
        job_root=tmp_path / "project",
        target_file=target,
        scope_value="MAT 1:1",
        before_text=before,
        after_text=middle,
        transaction_id="ZZZZZZZZZZZZ-first",
        task_id="TASK-1",
        run_id="S",
        created_utc=created,
    )
    second = record_target_commit(
        job_root=tmp_path / "project",
        target_file=target,
        scope_value="MAT 1:1",
        before_text=middle,
        after_text=after,
        transaction_id="AAAAAAAAAAAA-second",
        task_id="TASK-2",
        run_id="S",
        created_utc=created,
    )
    rows = list_target_history(tmp_path / "project", scope_value="MAT 1:1")
    assert rows[0]["commit_id"] == second["commit_id"]
    assert rows[1]["commit_id"] == first["commit_id"]


def test_poetry_stanza_is_maximal_uninterrupted_poetry_run() -> None:
    """q/qm/qr/qc indentation changes remain one unit until an explicit structural breaker."""
    text = (
        "\\id PSA Fixture\n"
        "\\c 1\n"
        "\\cl Psalm 1\n"
        "\\d Superscription\n"
        "\\q1\n\\v 1 One.\n"
        "\\q2\n\\v 2 Two.\n"
        "\\qm1\n\\v 3 Three.\n"
        "\\qr\n\\v 4 Refrain.\n"
        "\\qc\n\\v 5 Centered.\n"
        "\\b\n"
        "\\q1\n\\v 6 New stanza.\n"
        "\\qa Aleph\n"
        "\\q1\n\\v 7 Acrostic unit.\n"
        "\\s1 New section\n"
        "\\q1\n\\v 8 Section poetry.\n"
    )
    rows = index_usfm_structure(text, "PSA")
    first_ids = {row["discourse_unit_id"] for row in rows[:5]}
    assert len(first_ids) == 1
    assert all(row["discourse_unit_kind"] == "POETRY_STANZA" for row in rows[:5])
    assert rows[5]["discourse_unit_id"] != rows[4]["discourse_unit_id"]
    assert rows[6]["discourse_unit_id"] != rows[5]["discourse_unit_id"]
    assert rows[7]["discourse_unit_id"] != rows[6]["discourse_unit_id"]


def test_list_li1_starts_major_unit_and_li2_children_stay_with_it() -> None:
    """lh/lf break list flow while each li1 owns its following subordinate list paragraphs."""
    text = (
        "\\id MAT Fixture\n\\c 1\n"
        "\\lh Header\n"
        "\\li1\n\\v 1 Major A\n"
        "\\li2\n\\v 2 Detail A\n"
        "\\li1\n\\v 3 Major B\n"
        "\\li2\n\\v 4 Detail B\n"
        "\\lf Footer\n"
        "\\p\n\\v 5 Prose\n"
    )
    rows = index_usfm_structure(text, "MAT")
    assert rows[0]["discourse_unit_kind"] == "LIST_MAJOR"
    assert rows[0]["discourse_unit_id"] == rows[1]["discourse_unit_id"]
    assert rows[2]["discourse_unit_kind"] == "LIST_MAJOR"
    assert rows[2]["discourse_unit_id"] == rows[3]["discourse_unit_id"]
    assert rows[2]["discourse_unit_id"] != rows[0]["discourse_unit_id"]
    assert rows[4]["discourse_unit_kind"] == "PROSE_PARAGRAPH"
    assert rows[4]["discourse_unit_id"] != rows[3]["discourse_unit_id"]


def test_planner_honours_an_explicit_primary_discourse_ceiling() -> None:
    """A nonzero specialist policy may still impose a hard discourse-unit ceiling."""
    records = tuple(
        EvidenceRecord(
            book="MAT",
            chapter=1,
            verse_start=verse,
            verse_end=verse,
            payload={"body_text": f"Verse {verse}"},
            discourse_unit_id="MAT-D001" if verse <= 2 else "MAT-D002",
            discourse_unit_kind="PROSE_PARAGRAPH",
            discourse_unit_marker="p",
        )
        for verse in range(1, 5)
    )
    policy = EvidencePolicy(
        target_estimated_tokens=10000,
        hard_estimated_tokens=20000,
        hard_serialized_bytes=100000,
        minimum_target_tokens=1,
        maximum_primary_verse_units=20,
        maximum_primary_discourse_units=1,
        context_before_verses=0,
        context_after_verses=0,
    )
    units = plan_work_units(records, policy, unit_prefix="SAW-RTC")
    assert len(units) == 2
    assert [[item.verse_start for item in unit.primary] for unit in units] == [[1, 2], [3, 4]]
    assert all(len(unit.to_dict()["primary_discourse_units"]) == 1 for unit in units)


def test_normal_saw_policy_coalesces_short_discourse_units(package_root: Path) -> None:
    """The shipped RTC policy must not turn every short paragraph into a microtask."""
    profile = yaml.safe_load(
        (package_root / "system" / "config" / "workflows" / "saw" / "profile.yml").read_text(encoding="utf-8")
    )
    policy = EvidencePolicy.from_mapping(profile["evidence_policies"]["rtc"])
    records = tuple(
        EvidenceRecord(
            book="MAT",
            chapter=1,
            verse_start=verse,
            verse_end=verse,
            payload={"body_text": f"Short paragraph {verse}."},
            discourse_unit_id=f"MAT-D{verse:03d}",
            discourse_unit_kind="PROSE_PARAGRAPH",
            discourse_unit_marker="p",
        )
        for verse in range(1, 9)
    )

    units = plan_work_units(records, policy, unit_prefix="SAW-RTC")

    assert policy.maximum_primary_discourse_units == 0
    assert policy.preferred_primary_discourse_units == 4
    assert policy.context_before_verses == policy.context_after_verses == 1
    assert len(units) == 1
    assert len(units[0].to_dict()["primary_discourse_units"]) == 8
    assert units[0].to_dict()["primary_scope"] == "MAT 1:1-8"




def test_shipped_focus_batch_caps_sharpen_model_work_without_splitting_discourse(package_root: Path) -> None:
    """Ship conservative discourse-unit caps for RTC/focused/OL and BIC INSPECT focus."""
    saw = yaml.safe_load(
        (package_root / "system" / "config" / "workflows" / "saw" / "profile.yml").read_text(encoding="utf-8")
    )
    bic = yaml.safe_load(
        (package_root / "system" / "config" / "workflows" / "bic" / "profile.yml").read_text(encoding="utf-8")
    )
    assert saw["evidence_policies"]["rtc"]["maximum_primary_discourse_units"] == 0
    assert saw["evidence_policies"]["rtc"]["preferred_primary_discourse_units"] == 4
    assert saw["evidence_policies"]["focused"]["maximum_primary_discourse_units"] == 2
    assert saw["evidence_policies"]["ol"]["maximum_primary_discourse_units"] == 1
    assert bic["evidence_policies"]["inspect"]["maximum_primary_discourse_units"] == 4


def test_explicit_discourse_partition_routes_real_context_packets(package_root: Path, make_workspace) -> None:
    """A partitioned SAW child receives labelled adjacent WIP and REFERENCE context."""
    root = make_workspace(qualification_status="VALIDATED", verse_max=4)
    text = (
        "\\id MAT Fixture\n\\c 1\n"
        "\\p\n\\v 1 First paragraph one.\n\\v 2 First paragraph two.\n"
        "\\p\n\\v 3 Second paragraph one.\n\\v 4 Second paragraph two.\n"
    )
    for project_id in ("usWIP", "usNIVv2"):
        (storage_layout(root).projects_root / project_id / "41MAT.SFM").write_text(text, encoding="utf-8")
    profile_path = root / "system" / "config" / "workflows" / "saw" / "profile.yml"
    profile = yaml.safe_load(profile_path.read_text(encoding="utf-8"))
    profile["evidence_policies"]["rtc"] = dict(profile["evidence_policies"]["default"])
    profile["evidence_policies"]["rtc"]["maximum_primary_discourse_units"] = 1
    profile["evidence_policies"]["rtc"]["context_before_verses"] = 1
    profile["evidence_policies"]["rtc"]["context_after_verses"] = 1
    profile_path.write_text(yaml.safe_dump(profile, sort_keys=False), encoding="utf-8")
    _initialize_fixture(package_root, root)
    config = load_ecosystem(root / "ecosystem.yml")

    result = create_act_task(
        config,
        workflow="saw",
        operation="rtc",
        output_project_id="usWIP",
        contemporary_source_id="usNIVv2",
        scope_value="MAT 1:1-4",
        rtc_stage="REFERENCE_TEXT_COMPARISON",
    )
    assert result["status"] == "PARTITIONED"
    assert [row["scope"] for row in result["work_units"]] == ["MAT 1:1-2", "MAT 1:3-4"]
    manifests = []
    for row in result["work_units"]:
        manifest = __import__("json").loads(Path(row["manifest_path"]).read_text(encoding="utf-8"))
        manifests.append(manifest)
        assert manifest["rtc_stage"] == "REFERENCE_TEXT_COMPARISON"
        assert manifest["context_budget"]["policy"]["maximum_primary_discourse_units"] == 1
        assert manifest["packets"]["context_contemporary_source"]["context_mode"] == "CONTEXT_ONLY"
        assert manifest["packets"]["context_output_project"]["context_mode"] == "CONTEXT_ONLY"
        assert "REFERENCE_CONTEXT" in manifest["allowed_evidence_ids"]
        assert "WIP_CONTEXT" in manifest["allowed_evidence_ids"]
    assert manifests[0]["context_references"] == {
        "mode": "CONTEXT_ONLY",
        "before": [],
        "after": ["MAT 1:3"],
    }
    assert manifests[1]["context_references"] == {
        "mode": "CONTEXT_ONLY",
        "before": ["MAT 1:2"],
        "after": [],
    }
    assert manifests[0]["expected_references"] == ["MAT 1:1", "MAT 1:2"]
    assert manifests[1]["expected_references"] == ["MAT 1:3", "MAT 1:4"]

def test_bic_conditional_ol_is_one_question_and_one_raw_scripture_verse() -> None:
    """Conditional BIC OL transport must not leak neighbouring SOURCE/OL Scripture."""
    challenges = {
        "challenges": [
            {
                "challenge_id": "CH-V1",
                "scripture_reference": "MAT 1:2",
                "category": "VERB_CHOICE",
                "summary": "Resolve the disputed verb",
                "risk": {"before_ol": 2, "material_triggers": ["semantic ambiguity"]},
                "ol_referral": {"performed": False},
            }
        ]
    }
    requests = _conditional_requests({"output/translation-challenges.json": __import__("json").dumps(challenges)})
    assert len(requests) == 1
    assert requests[0]["scripture_reference"] == "MAT 1:2"
    assert "verbal sense/function" in requests[0]["question"]

    source = "\\id MAT Source\n\\c 1\n\\v 1 FIRST\n\\v 2 SECOND\n\\v 3 THIRD\n"
    ol = "\\id MAT Greek\n\\c 1\n\\v 1 G1\n\\v 2 G2\n\\v 3 G3\n"
    focused = {
        path: content
        for path, content, _ in _micro_scope_reads(
            [
                ("workspace_data/task/packet/source.sfm", source, AUTHORIZED_CONTENT_EVIDENCE),
                (
                    "workspace_data/task/packet/target-language-profile.json",
                    "complete target language profile",
                    LINGUISTIC_COMPETENCE_RULES,
                ),
                ("system/config/rules.yml", "rules", PROCESS_CONTROL),
            ],
            [
                (
                    "workspace_data/task/packet/original-language.sfm",
                    ol,
                    AUTHORIZED_CONTENT_EVIDENCE,
                ),
                (
                    "workspace_data/task/packet/ol-authority-profile.yml",
                    "complete Ancient Greek authority profile",
                    AUTHORITY_INTERPRETATION_RULES,
                ),
            ],
            "MAT 1:2",
        )
    }
    assert "SECOND" in focused["workspace_data/task/packet/source.sfm"]
    assert "FIRST" not in focused["workspace_data/task/packet/source.sfm"]
    assert "THIRD" not in focused["workspace_data/task/packet/source.sfm"]
    assert "G2" in focused["workspace_data/task/packet/original-language.sfm"]
    assert "G1" not in focused["workspace_data/task/packet/original-language.sfm"]
    assert "G3" not in focused["workspace_data/task/packet/original-language.sfm"]
    assert focused["workspace_data/task/packet/target-language-profile.json"] == "complete target language profile"
    assert focused["workspace_data/task/packet/ol-authority-profile.yml"] == "complete Ancient Greek authority profile"
    assert "system/config/rules.yml" not in focused


def test_bic_conditional_ol_never_broadens_a_multi_verse_challenge() -> None:
    """A range challenge gets no OL check (never a broadened one); it is flagged so REWRITE can stand."""
    raw = __import__("json").dumps(
        {
            "challenges": [
                {
                    "challenge_id": "CH-RANGE",
                    "scripture_reference": "MAT 1:1-2",
                    "category": "VERB_CHOICE",
                    "risk": {"before_ol": 2, "material_triggers": ["ambiguity"]},
                    "ol_referral": {"performed": False},
                },
                {
                    "challenge_id": "CH-ONE",
                    "scripture_reference": "MAT 1:3",
                    "category": "VERB_CHOICE",
                    "risk": {"before_ol": 2, "material_triggers": ["ambiguity"]},
                    "ol_referral": {"performed": False},
                },
            ]
        }
    )
    requests = _conditional_requests({"output/translation-challenges.json": raw})
    assert [(row["challenge_id"], row.get("unavailable_code")) for row in requests] == [
        ("CH-RANGE", "BIC_OL_MICROSCOPE_NOT_SINGLE_VERSE"),
        ("CH-ONE", None),
    ]
    assert "question" not in requests[0]
    assert requests[1]["scripture_reference"] == "MAT 1:3"

def test_hardening_schedules_every_test_module(package_root: Path) -> None:
    """The documented hardening gate must automatically include every test_*.py module."""
    scripts = str(package_root / "system" / "tools")
    sys.path.insert(0, scripts)
    try:
        hardening = importlib.import_module("hardening")
        batches, discovered, errors = hardening._scheduled_test_batches(package_root)
    finally:
        sys.path.remove(scripts)
        sys.modules.pop("hardening", None)
    scheduled = [path for batch in batches for path in batch[1:]]
    assert errors == []
    assert sorted(scheduled) == sorted(discovered)


def test_hardening_shards_cover_every_module_exactly_once(package_root: Path) -> None:
    """Sorted modulo sharding must cover the discovered module inventory once with no overlap."""
    scripts = str(package_root / "system" / "tools")
    sys.path.insert(0, scripts)
    try:
        hardening = importlib.import_module("hardening")
        all_scheduled: list[str] = []
        discovered_reference: list[str] | None = None
        for shard_index in range(4):
            batches, discovered, errors = hardening._scheduled_test_batches(
                package_root, shard_count=4, shard_index=shard_index
            )
            assert errors == []
            if discovered_reference is None:
                discovered_reference = discovered
            else:
                assert discovered == discovered_reference
            scheduled = [path for batch in batches for path in batch[1:]]
            assert scheduled == [
                path for position, path in enumerate(discovered) if position % 4 == shard_index
            ]
            all_scheduled.extend(scheduled)
        assert discovered_reference is not None
        assert sorted(all_scheduled) == sorted(discovered_reference)
        assert len(all_scheduled) == len(set(all_scheduled))
    finally:
        sys.path.remove(scripts)
        sys.modules.pop("hardening", None)


def test_hardening_stages_bundle_root_but_hashes_and_tests_app_root(package_root: Path, tmp_path: Path) -> None:
    """Keep release-tree copying separate from the exact app source hash bound into receipts."""
    scripts = str(package_root / "system" / "tools")
    sys.path.insert(0, scripts)
    try:
        hardening = importlib.import_module("hardening")
        assert hardening.APP_ROOT == package_root
        assert hardening.BUNDLE_ROOT == package_root.parent
        stage = tmp_path / "bundle"
        stage.mkdir()
        assert hardening._copy_source_tree(hardening.BUNDLE_ROOT, stage) == []
        staged_app = stage / "app"
        assert (staged_app / "system" / "tests").is_dir()
        assert hardening._source_tree_sha256(staged_app) == hardening._source_tree_sha256(package_root)
    finally:
        sys.path.remove(scripts)
        sys.modules.pop("hardening", None)


def test_formal_hardening_combine_requires_complete_exact_hash_shards(package_root: Path, tmp_path: Path) -> None:
    """The combine gate accepts only complete PASS shards bound to the current governed source hash."""
    scripts = str(package_root / "system" / "tools")
    sys.path.insert(0, scripts)
    try:
        hardening = importlib.import_module("hardening")
        _batches, discovered, errors = hardening._scheduled_test_batches(package_root)
        assert errors == []
        source_hash = hardening._source_tree_sha256(package_root)
        receipt_paths: list[Path] = []
        for shard_index in range(3):
            scheduled = [
                path for position, path in enumerate(discovered) if position % 3 == shard_index
            ]
            receipt = {
                "schema_version": hardening.RECEIPT_SCHEMA_VERSION,
                "status": "PASS",
                "source_tree_sha256": source_hash,
                "governed_source_unchanged": True,
                "shard_count": 3,
                "shard_index": shard_index,
                "discovered_tests": discovered,
                "scheduled_tests": scheduled,
                "test_cases_discovered": 0,
                "tests_passed": 0,
                "tests_failed": 0,
                "tests_skipped": 0,
                "errors": [],
                "warnings": [],
                "steps": [
                    {"name": "post_schema_validation", "returncode": 0},
                    {"name": "post_package_validation", "returncode": 0},
                    {"name": "post_deep_audit", "returncode": 0},
                ],
            }
            path = tmp_path / f"shard-{shard_index}.json"
            path.write_text(json.dumps(receipt), encoding="utf-8")
            receipt_paths.append(path)
        combined = hardening.combine_reports(receipt_paths, expected_source_sha256=source_hash)
        assert combined["status"] == "PASS"
        assert combined["formal_combine"] == "PASS"
        assert combined["test_modules_scheduled_exactly_once"] is True
        assert combined["test_files_discovered"] == len(discovered)
        assert combined["test_files_scheduled"] == len(discovered)
        assert combined["schema_validation"] == "PASS"
        assert combined["package_validation"] == "PASS"
        assert combined["deep_audit"] == "PASS"
        assert combined["errors"] == []
        assert combined["warnings"] == []
    finally:
        sys.path.remove(scripts)
        sys.modules.pop("hardening", None)


def test_rtc_auto_partition_sizes_complete_wip_reference_route(package_root: Path, make_workspace) -> None:
    """RTC auto-partition must use WIP+Reference SFM, not WIP alone, as its hard route guard."""
    root = make_workspace(qualification_status="VALIDATED", verse_max=2)
    phrase = "alpha beta gamma delta epsilon zeta eta theta iota kappa lambda mu " * 8
    wip = f"\\id MAT Fixture\n\\c 1\n\\p\n\\v 1 {phrase}\n\\v 2 {phrase}\n"
    ref = f"\\id MAT Fixture\n\\c 1\n\\p\n\\v 1 {phrase}\n\\v 2 {phrase}\n"
    (storage_layout(root).projects_root / "usWIP" / "41MAT.SFM").write_text(wip, encoding="utf-8")
    (storage_layout(root).projects_root / "usNIVv2" / "41MAT.SFM").write_text(ref, encoding="utf-8")
    profile_path = root / "system" / "config" / "workflows" / "saw" / "profile.yml"
    profile = yaml.safe_load(profile_path.read_text(encoding="utf-8"))
    profile["evidence_policies"]["rtc"] = dict(profile["evidence_policies"]["default"])
    profile["evidence_policies"]["rtc"]["target_estimated_tokens"] = 350
    profile["evidence_policies"]["rtc"]["minimum_target_tokens"] = 1
    profile["evidence_policies"]["rtc"]["hard_estimated_tokens"] = 400
    profile["evidence_policies"]["rtc"]["hard_serialized_bytes"] = 100000
    profile["evidence_policies"]["rtc"]["context_before_verses"] = 0
    profile["evidence_policies"]["rtc"]["context_after_verses"] = 0
    profile_path.write_text(yaml.safe_dump(profile, sort_keys=False), encoding="utf-8")
    _initialize_fixture(package_root, root)
    config = load_ecosystem(root / "ecosystem.yml")

    result = create_act_task(
        config,
        workflow="saw",
        operation="rtc",
        output_project_id="usWIP",
        contemporary_source_id="usNIVv2",
        scope_value="MAT 1:1-2",
        rtc_stage="REFERENCE_TEXT_COMPARISON",
    )

    assert result["status"] == "PARTITIONED"
    assert [row["scope"] for row in result["work_units"]] == ["MAT 1:1", "MAT 1:2"]


def test_hardening_uses_setup_selected_host_capability_receipt(package_root: Path) -> None:
    """Formal hardening must derive its worker ceiling from setup state, never live redetection."""
    text = (package_root / "system" / "tools" / "hardening.py").read_text(encoding="utf-8")
    assert "load_host_capability(APP_ROOT)" in text
    assert "capability = detect_host_capability()" not in text


def test_hardening_splits_large_modules_into_bounded_node_groups(package_root: Path) -> None:
    """Formal hardening must split long files into bounded pytest node groups instead of timing out whole modules."""
    scripts = str(package_root / "system" / "tools")
    sys.path.insert(0, scripts)
    try:
        hardening = importlib.import_module("hardening")
        nodes = tuple(f"system/tests/test_long.py::test_case_{index:02d}" for index in range(23))
        groups = hardening._bounded_pytest_targets("system/tests/test_long.py", nodes)
        assert hardening.MAX_PYTEST_NODES_PER_PROCESS == 8
        assert [len(group) for group in groups] == [8, 8, 7]
        assert [node for group in groups for node in group] == list(nodes)
        short = nodes[:5]
        assert hardening._bounded_pytest_targets("system/tests/test_short.py", short) == (
            ("system/tests/test_short.py",),
        )
    finally:
        sys.path.remove(scripts)
        sys.modules.pop("hardening", None)


def test_hardening_node_collector_accepts_pytest_root_relative_paths(
    package_root: Path, monkeypatch
) -> None:
    """Collected node IDs may be rooted at ``system/`` even when scheduling uses bundle-relative paths."""
    scripts = str(package_root / "system" / "tools")
    sys.path.insert(0, scripts)
    try:
        hardening = importlib.import_module("hardening")
        collect_step = {
            "name": "pytest_collect_long",
            "command": [],
            "returncode": 0,
            "stdout": (
                "tests/test_long.py::test_one\n"
                "tests/test_long.py::test_two[param]\n"
                "2 tests collected in 0.01s\n"
            ),
            "stderr": "",
            "timed_out": False,
            "summary_cleanup": False,
        }
        monkeypatch.setattr(hardening, "run", lambda *_args, **_kwargs: collect_step)
        nodes, step = hardening._collect_module_node_ids(
            package_root, "system/tests/test_long.py", name="long"
        )
        assert step is collect_step
        assert nodes == (
            "system/tests/test_long.py::test_one",
            "system/tests/test_long.py::test_two[param]",
        )
    finally:
        sys.path.remove(scripts)
        sys.modules.pop("hardening", None)


def test_hardening_module_runner_uses_bounded_node_groups(
    package_root: Path, tmp_path: Path, monkeypatch
) -> None:
    """A long scheduled module is one receipt step but executes through bounded node-group subprocesses."""
    scripts = str(package_root / "system" / "tools")
    sys.path.insert(0, scripts)
    try:
        hardening = importlib.import_module("hardening")
        expected_hash = "a" * 64
        fake_bundle = tmp_path / "bundle-source"
        fake_bundle.mkdir()
        monkeypatch.setattr(hardening, "BUNDLE_ROOT", fake_bundle)
        monkeypatch.setattr(hardening, "APP_ROOT", fake_bundle / "app")

        def fake_copy(_source: Path, destination: Path) -> list[str]:
            """Create the minimal staged app directory required by the isolated-runner contract test."""
            (destination / "app").mkdir(parents=True, exist_ok=True)
            return []

        monkeypatch.setattr(hardening, "_copy_source_tree", fake_copy)
        monkeypatch.setattr(hardening, "_source_tree_sha256", lambda _path: expected_hash)
        nodes = tuple(f"system/tests/test_long.py::test_case_{index:02d}" for index in range(17))
        collect_step = {
            "name": "pytest_collect_long",
            "command": [],
            "returncode": 0,
            "stdout": "",
            "stderr": "",
            "timed_out": False,
            "summary_cleanup": False,
        }
        monkeypatch.setattr(
            hardening,
            "_collect_module_node_ids",
            lambda _target, _test_path, *, name: (nodes, collect_step),
        )
        commands: list[list[str]] = []

        def fake_run(command: list[str], _cwd: Path, *, name: str, timeout: int = 300) -> dict:
            """Capture bounded pytest commands and return deterministic passing subprocess results."""
            commands.append(command)
            passed = len([arg for arg in command if "::" in arg]) or 1
            return {
                "name": name,
                "command": command,
                "returncode": 0,
                "stdout": f"{passed} passed in 0.01s\n",
                "stderr": "",
                "timed_out": False,
                "summary_cleanup": False,
            }

        monkeypatch.setattr(hardening, "run", fake_run)
        step = hardening._run_test_module_isolated(
            "system/tests/test_long.py", name="long", expected_hash=expected_hash
        )
        assert step["returncode"] == 0
        assert step["bounded_node_groups"] == 3
        assert [len([arg for arg in command if "::" in arg]) for command in commands] == [8, 8, 1]
        assert step["workspace_governed_source_unchanged"] is True
    finally:
        sys.path.remove(scripts)
        sys.modules.pop("hardening", None)


def test_merge_keeps_dropped_verses_and_widens_drops_across_continuation_tails() -> None:
    """A failing verse keeps its TARGET text, and no kept verse is spliced to its neighbour's tail lines."""
    before = "\\id MAT\n\\c 1\n\\q1\n\\v 1 old one\n\\q2 old one tail\n\\v 2 old two\n\\v 3 old three\n"
    candidate = "\\id MAT\n\\c 1\n\\q1\n\\v 1 new one\n\\q2 new one tail\n\\v 2 new two\n\\v 3 new three\n"
    # Verse 2 failing drags verse 1 with it because the tail of verse 1 is stored in verse 2's block.
    assert expand_unsafe_drops(candidate, "MAT 1:1-3", {(1, 2, 2)}) == {(1, 1, 1), (1, 2, 2)}
    assert expand_unsafe_drops(candidate, "MAT 1:1-3", {(1, 3, 3)}) == {(1, 3, 3)}
    drop = expand_unsafe_drops(candidate, "MAT 1:1-3", {(1, 2, 2)})
    merged = merge_bounded_usfm(before, drop_verse_blocks(candidate, drop), "MAT 1:1-3", keep_existing=drop)
    assert merged == before.replace("old three", "new three")


def test_ol_micro_grammar_issue_may_cite_a_routed_rule_pass_one_left_out() -> None:
    """An OL micro issue on a routed rule that pass 1 omitted is recorded, not rejected."""
    files = {
        "output/rewrite.usfm": "\\c 1\n\\v 1 current\n",
        "output/translation-challenges.json": json.dumps({
            "challenges": [{"challenge_id": "C1", "recommended_candidate_id": "A", "risk": {"before_ol": 3}}],
        }),
        "output/grammar-assessment.json": json.dumps({
            "rules": [{"rule_id": "R1", "status": "PASS", "evidence": ""}],
            "unresolved": [],
        }),
    }
    manifest = {"project_grammar": {"rule_ids": ["R1", "R2"]}}
    request = {"challenge_id": "C1", "scripture_reference": "MAT 1:1", "question": "Which verb sense?"}
    result = {
        "recommended_candidate_id": "A",
        "replacement_usfm": "",
        "after_ol_risk": 2,
        "recommended_action": "Keep A.",
        "ol_evidence_summary": "Aorist indicative.",
        "ol_words": [],
        "grammar_issues": [{"rule_id": "R2", "evidence": "Agreement lost."}],
        "grammar_unresolved_additions": [],
    }
    updated = _apply_bic_ol_micro_result(files, manifest, request, result)
    rules = json.loads(updated["output/grammar-assessment.json"])["rules"]
    assert [row["rule_id"] for row in rules] == ["R1", "R2"]
    assert rules[1]["status"] == "ISSUE"
    assert "Agreement lost." in rules[1]["evidence"]
    unknown = dict(result, grammar_issues=[{"rule_id": "R9", "evidence": "Not a routed rule."}])
    with pytest.raises(ValidationError):
        _apply_bic_ol_micro_result(files, manifest, request, unknown)


def test_existing_target_text_ignores_empty_markers_headings_and_note_only_verses() -> None:
    """Only verses with readable text count; poetry tails belong to their verse."""
    from sage.bounded_target import existing_text_references

    text = (
        "\\id MRK\n\\c 1\n\\p\n\\v 1 Hello there.\n\\v 2\n\\q1\n"
        "\\v 3 \\f + \\fr 1:3 \\ft note\\f*\n\\q1\n\\v 4\n\\q2 poetry tail\n\\s Heading\n\\p\n\\v 5\n"
    )
    assert existing_text_references(text, "MRK 1") == ["MRK 1:1", "MRK 1:4"]
    assert existing_text_references(text, "MRK 1:2-3") == []
    assert existing_text_references("", "MRK 1") == []


def test_target_commit_history_lists_the_verses_whose_text_was_replaced(tmp_path: Path) -> None:
    """The commit record names replaced verses; an empty verse that gains text is not a replacement."""
    from sage.bounded_target import record_target_commit

    before = "\\id MRK\n\\c 1\n\\p\n\\v 1 Old one.\n\\v 2\n\\v 3 Old three.\n"
    after = "\\id MRK\n\\c 1\n\\p\n\\v 1 New one.\n\\v 2 New two.\n\\v 3 Old three.\n"
    record = record_target_commit(
        job_root=tmp_path, target_file=tmp_path / "41MRK.SFM", scope_value="MRK 1", before_text=before,
        after_text=after, transaction_id="T" * 16, task_id="TASK", run_id="RUN",
        created_utc="2026-10-22T00:00:00+00:00",
    )
    assert record["replaced_existing_text"] == ["MRK 1:1"]


def test_target_history_is_staged_in_the_commit_transaction(tmp_path: Path) -> None:
    """RS-1: TARGET and its history commit together; a refused history leaves TARGET unchanged."""
    import pytest

    from sage.bounded_target import list_target_history, record_target_commit
    from sage.errors import ValidationError
    from sage.transactions import FileTransaction

    before = "\\id MAT T\n\\c 1\n\\v 1 OLD\n"
    after = "\\id MAT T\n\\c 1\n\\v 1 NEW\n"
    target = tmp_path / "project" / "41MAT.SFM"
    target.parent.mkdir()
    target.write_text(before, encoding="utf-8")
    job_root = tmp_path / "job"

    tx = FileTransaction(tmp_path / "tx", operation="TEST", allowed_roots=(target.parent, job_root))
    tx.stage_text(target, after)
    record_target_commit(
        job_root=job_root, target_file=target, scope_value="MAT 1:1", before_text=before,
        after_text=after, transaction_id=tx.transaction_id, task_id="TASK", run_id="RUN",
        created_utc="2026-12-03T00:00:00Z", transaction=tx,
    )
    assert list_target_history(job_root) == []  # nothing is written before the commit
    tx.commit()
    assert target.read_text(encoding="utf-8") == after
    rows = list_target_history(job_root, scope_value="MAT 1:1")
    assert len(rows) == 1 and rows[0]["transaction_id"] == tx.transaction_id

    empty_after = "\\id MAT T\n\\c 1\n"
    tx2 = FileTransaction(tmp_path / "tx", operation="TEST", allowed_roots=(target.parent, job_root))
    tx2.stage_text(target, empty_after)
    with pytest.raises(ValidationError) as caught:
        record_target_commit(
            job_root=job_root, target_file=target, scope_value="MAT 1:1", before_text=after,
            after_text=empty_after, transaction_id=tx2.transaction_id, task_id="TASK", run_id="RUN",
            created_utc="2026-12-03T00:00:01Z", transaction=tx2,
        )
    assert caught.value.code == "TARGET_HISTORY_AFTER_SCOPE_EMPTY"
    assert target.read_text(encoding="utf-8") == after
    assert len(list_target_history(job_root)) == 1
