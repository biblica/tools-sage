"""Reuse of finished RTC/STC units by a replacement Run (Run stop policy, Proceed family P1)."""

from __future__ import annotations

import io
import json
from pathlib import Path

from sage.act_tasks import create_act_task
from sage.executors.base import ProviderResponse
from sage.jobs import JobStore
from sage.llm_tasks import execute_task
from sage.menu import MenuIO, SageControlCenter, ScriptedInput
from sage.registry import load_ecosystem
from sage.atomic import atomic_write_json
from sage.hashing import sha256_file
from sage.storage import storage_layout
from sage.unit_reuse import model_input_fingerprint, readdress_response, reuse_source, write_reuse_source

from tests.test_authority_boundaries import _initialize
from tests.test_llm_harness import _fake_codex_status, _qualify_test_route, _synthetic_task

FOCUS = "Is the meaning clear?"
CHECK = "MEANING_EQUIVALENCE"
SCOPE = "MAT 1:1-2"


def _write_book(root: Path, project: str, verse_two: str = "Gamma delta.") -> None:
    """Write a two-verse Matthew book for one project of the test workspace."""
    path = root.parent / "localdata" / "work" / "projects" / project / "41MAT.SFM"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"\\id MAT\n\\c 1\n\\v 1 Alpha beta.\n\\v 2 {verse_two}\n", encoding="utf-8")


class _CountingExecutor:
    """Fake provider that counts model calls and answers every focused check with one finding."""

    def __init__(self) -> None:
        """Start with no model calls counted."""
        self.calls = 0

    def status(self, **_kwargs):
        """Expose a deterministic live catalog for policy routing."""
        return _fake_codex_status()

    def execute(self, request):
        """Return one schema envelope addressed to the task named in the prompt's manifest."""
        self.calls += 1
        task_id = request.prompt.split('"task_id": "', 1)[1].split('"', 1)[0]
        semantic = {
            "review_summary": "The translation keeps the meaning of the Reference in both verses.",
            "findings": [{
                "finding_id": "F001",
                "target_reference": "MAT 1:1",
                "category": "MEANING",
                "issue": "The wording is slightly less natural than the Reference in this verse.",
                "required_action": "Consider a more natural word order for this verse.",
                "action_level": "CONSIDER",
                "confidence": "MEDIUM",
                "evidence_ids": ["WIP", "REFERENCE"],
                "grammar_rule_ids": [],
                "original_language_evidence": "",
            }],
            "answer": "The meaning is clear and matches the Reference.",
            "structural_adjudications": [],
        }
        payload = {"schema_version": "1.0", "task_id": task_id, "files": {"output/findings.json": semantic}}
        return ProviderResponse("codex", request.model, json.dumps(payload), {"fake": True}, request.reasoning_effort)


def _workspace(package_root, make_workspace, monkeypatch):
    """Return a qualified SAW workspace with WIP and Reference text and a counting fake provider."""
    root = make_workspace(configured=True, qualification_status="VALIDATED")
    _write_book(root, "usWIP")
    _write_book(root, "usNIVv2")
    _initialize(package_root, root)
    _qualify_test_route(root, skill_id="rtc-focused-check", model="gpt-5.6-sol", reasoning_id="high")
    executor = _CountingExecutor()
    monkeypatch.setattr("sage.llm_tasks.make_executor", lambda provider, settings: executor)
    store = JobStore(root, root / "ecosystem.yml")
    job = next(item for item in store.bootstrap_default_jobs() if item.tool == "saw")
    return root, store, job, executor


def _plan_unit(root: Path, job, run) -> Path:
    """Plan the focused check of the test scope into one Run and return its manifest path."""
    task = create_act_task(
        load_ecosystem(root / "ecosystem.yml"),
        workflow="saw",
        operation="focused",
        output_project_id="usWIP",
        contemporary_source_id="usNIVv2",
        scope_value=SCOPE,
        focus=FOCUS,
        check_type=CHECK,
        job_id=job.job_id,
        run_id=run.run_id,
    )
    return Path(task["manifest_path"])


def _execute(root: Path, manifest: Path, *, finalize: bool = True) -> dict:
    """Execute one unit; mark it finalized the way a successful submit does."""
    result = execute_task(load_ecosystem(root / "ecosystem.yml"), task_manifest=manifest)
    if finalize:
        (manifest.parent / "validation" / "submission.json").write_text(
            json.dumps({"status": "FINALIZED"}) + "\n", encoding="utf-8"
        )
    return result


def _new_run(store, job):
    """Create the focused-check Run of the test scope."""
    return store.create_run(job, operation="focused", scope=SCOPE, focus=FOCUS, check_type=CHECK)


def test_fingerprint_ignores_run_identifiers_and_digests_only() -> None:
    """Run and task ids and opaque digests are taken out; any other difference changes the fingerprint."""
    schema = {"type": "object"}
    first = model_input_fingerprint(
        f"run R-1 task T7 prior P3 hash {'a' * 64} text", schema, identifiers=("R-1", "T7", "P3")
    )
    second = model_input_fingerprint(
        f"run R-2 task T9 prior P8 hash {'b' * 64} text", schema, identifiers=("R-2", "T9", "P8")
    )
    changed = model_input_fingerprint(
        f"run R-2 task T9 prior P8 hash {'b' * 64} TEXT", schema, identifiers=("R-2", "T9", "P8")
    )
    other_schema = model_input_fingerprint(
        f"run R-2 task T9 prior P8 hash {'b' * 64} text", {"type": "array"}, identifiers=("R-2", "T9", "P8")
    )
    assert first == second
    assert len({first, changed, other_schema}) == 3


def test_readdress_response_names_the_replacement_task() -> None:
    """Only the envelope task id changes; anything without a task id is replayed unchanged."""
    fenced = '```json\n{"task_id": "OLD", "files": {"a": 1}}\n```'
    assert json.loads(readdress_response(fenced, task_id="NEW")) == {"task_id": "NEW", "files": {"a": 1}}
    micro = '{"challenge_id": "CH-1"}'
    assert readdress_response(micro, task_id="NEW") == micro
    assert readdress_response("not json", task_id="NEW") == "not json"


def test_replacement_run_reuses_unchanged_unit_without_a_model_call(
    package_root, make_workspace, monkeypatch
) -> None:
    """Planned from the same inputs, the replacement unit replays the finished result with no model call."""
    root, store, job, executor = _workspace(package_root, make_workspace, monkeypatch)
    first_run = _new_run(store, job)
    first_manifest = _plan_unit(root, job, first_run)
    first = _execute(root, first_manifest)
    assert executor.calls == 1

    replacement = store.restart_run(job, first_run)
    assert reuse_source(replacement.root) == {
        "schema_version": "1.0",
        "source_run_id": first_run.run_id,
        "reason": "REPLACES_RUN",
    }
    manifest = _plan_unit(root, job, replacement)
    second = _execute(root, manifest)

    assert executor.calls == 1
    assert second["status"] == "EXECUTED"
    assert second["phase_count"] == 1
    assert second["reused_phases"] == 1
    assert second["provider_metadata"] == {"reused": True}
    assert second["model_input_sha256"] == first["model_input_sha256"]
    assert second["prompt_sha256"] != first["prompt_sha256"]
    assert second["reused_from"]["run_id"] == first_run.run_id
    assert second["reused_from"]["task_id"] == first["task_id"]
    assert second["reused_from"]["response_sha256"] == first["response_sha256"]
    assert first["reused_phases"] == 0 and "reused_from" not in first
    assert first["phase_model_input_sha256"] == [first["model_input_sha256"]]
    findings = json.loads((manifest.parent / "output" / "findings.json").read_text(encoding="utf-8"))
    earlier = json.loads((first_manifest.parent / "output" / "findings.json").read_text(encoding="utf-8"))
    # The outputs carry the replacement task's own identity, with the same findings.
    assert findings["findings"] == earlier["findings"]
    assert json.dumps(findings).count(replacement.run_id) >= json.dumps(earlier).count(first_run.run_id)
    assert first_run.run_id not in json.dumps(findings)


def test_changed_input_unfinished_or_tampered_unit_calls_the_model(
    package_root, make_workspace, monkeypatch
) -> None:
    """Reuse needs an exact input match and an intact finalized source unit; otherwise the unit runs."""
    root, store, job, executor = _workspace(package_root, make_workspace, monkeypatch)

    # Unfinished: the source unit executed but was never finalized.
    run_a = _new_run(store, job)
    _execute(root, _plan_unit(root, job, run_a), finalize=False)
    run_b = store.restart_run(job, run_a)
    assert "reused_from" not in _execute(root, _plan_unit(root, job, run_b))
    assert executor.calls == 2

    # Tampered: the saved provider response no longer matches its receipt.
    run_c = store.restart_run(job, run_b)
    tampered = next((run_b.root / "tasks").glob("*/validation/provider-responses/response-01.txt"))
    tampered.write_text(tampered.read_text(encoding="utf-8") + " ", encoding="utf-8")
    assert "reused_from" not in _execute(root, _plan_unit(root, job, run_c))
    assert executor.calls == 3

    # Changed input: the WIP text of the scope was edited between the Runs.
    run_d = store.restart_run(job, run_c)
    _write_book(root, "usWIP", verse_two="Gamma delta epsilon.")
    assert "reused_from" not in _execute(root, _plan_unit(root, job, run_d))
    assert executor.calls == 4


def test_new_run_after_a_terminated_run_reuses_its_finished_units(make_workspace) -> None:
    """Only a terminated earlier Run of the same request is a reuse source for a fresh Run."""
    root = make_workspace(configured=True, qualification_status="VALIDATED")
    store = JobStore(root, root / "ecosystem.yml")
    job = next(item for item in store.bootstrap_default_jobs() if item.tool == "saw")

    completed = _new_run(store, job)
    store.update_run(completed, status="COMPLETE")
    store.set_active_run(job, None)
    assert reuse_source(_new_run(store, job).root) is None

    terminated = store.list_runs(job, include_archived=False)[0]
    store.update_run(terminated, status="TERMINATED")
    store.set_active_run(job, None)
    after = _new_run(store, job)
    assert reuse_source(after.root) == {
        "schema_version": "1.0",
        "source_run_id": terminated.run_id,
        "reason": "AFTER_TERMINATED_RUN",
    }
    store.set_active_run(job, None)
    # A different request (other check type) never reuses that Run.
    other = store.create_run(job, operation="focused", scope=SCOPE, focus=FOCUS, check_type="PARTICIPANT_REFERENCE")
    assert reuse_source(other.root) is None


def test_operator_proceed_on_changed_inputs_starts_a_reusing_replacement_run(make_workspace) -> None:
    """At an ACT_INPUT_STALE stop, Proceed abandons the Run and queues a replacement that reuses units."""
    root = make_workspace(configured=True, qualification_status="VALIDATED")
    store = JobStore(root, root / "ecosystem.yml")
    job = next(item for item in store.bootstrap_default_jobs() if item.tool == "saw")
    run = store.create_run(job, operation="rtc", scope="MAT 1")
    center = SageControlCenter(
        sage_root=root,
        settings_path=root / "ecosystem.yml",
        io=MenuIO(input_func=ScriptedInput(["1", ""]), output=io.StringIO()),
        skip_setup=True,
        dry_run_provider=True,
    )
    event = {"reason_code": "ACT_INPUT_STALE", "message": "WIP changed after the task was created."}

    _run, keep_going = center._decide_at_stop(job, run, event)

    assert keep_going is False
    replacement = center._replacement_run
    assert replacement is not None
    assert center.store.load_run(job, run.run_id).status == "ABANDONED"
    assert center.store.active_run(job).run_id == replacement.run_id
    assert reuse_source(replacement.root)["source_run_id"] == run.run_id
    rendered = " ".join(center.io.output.getvalue().replace("║", " ").split())
    assert 'Proceed with "ACT_INPUT_STALE": start a replacement RUN' in rendered
    assert f"Replacement Run {replacement.run_id}" in rendered


# --- BIC: multi-phase replay (first pass + conditional OL micro-check) -------------------------------------


def _bic_rewrite_payload(task_id: str) -> dict:
    """Return a REWRITE first pass whose challenge triggers one conditional OL micro-check."""

    def candidate(identifier: str, rendering: str) -> dict:
        """Build one model-facing candidate."""
        return {
            "candidate_id": identifier, "form": rendering, "meaning_features": ["event"],
            "tone_and_force": "neutral", "register": "plain", "main_risk": "sense drift",
            "rejection_code": "", "rejection_reason": "",
        }

    challenges = {
        "challenges": [{
            "challenge_id": "CH-1",
            "scripture_reference": "MAT 1:1",
            "category": "VERB_CHOICE",
            "summary": "Resolve the disputed verb",
            "confidence": "MEDIUM",
            "candidates": [candidate("C1", "phase1"), candidate("C2", "phase2")],
            "recommended_candidate_id": "C1",
            "risk": {"before_ol": 2, "material_triggers": ["COMPETING_NON_EQUIVALENT_SENSES"]},
            "inherited_challenge_ids": [],
            "recommended_action": "Review the verb.",
        }],
        "minor_summary": {"by_category": {"REGISTER": 2}, "notes": []},
    }
    grammar = {
        "rules": [
            {"rule_id": "R1", "status": "PASS", "evidence": ""},
            {"rule_id": "R2", "status": "NOT_APPLICABLE", "evidence": ""},
        ],
        "unresolved": [],
    }
    return {
        "schema_version": "1.0",
        "task_id": task_id,
        "files": {
            "output/rewrite.usfm": "\\id MAT Fixture\n\\c 1\n\\v 1 phase1\n",
            "output/grammar-assessment.json": grammar,
            "output/translation-challenges.json": challenges,
        },
    }


class _BicExecutor:
    """Fake provider for the two REWRITE phases; counts calls per phase kind."""

    def __init__(self) -> None:
        """Start with no calls counted."""
        self.first_pass = 0
        self.micro = 0

    def status(self, **_kwargs):
        """Expose a deterministic live catalog for policy routing."""
        return _fake_codex_status()

    def execute(self, request):
        """Answer the first pass with a risky challenge and the micro-check with candidate C2."""
        if "SAGE BIC CONDITIONAL OL MICRO-ADJUDICATION" in request.prompt:
            self.micro += 1
            payload = {
                "schema_version": "1.0", "challenge_id": "CH-1", "scripture_reference": "MAT 1:1",
                "ol_evidence_summary": "The governed OL packet supports candidate C2.",
                "recommended_candidate_id": "C2", "after_ol_risk": 1,
                "replacement_usfm": "\\c 1\n\\v 1 phase2\n", "recommended_action": "Use candidate C2.",
                "grammar_issues": [], "grammar_unresolved_additions": [],
            }
        else:
            self.first_pass += 1
            task_id = request.prompt.rsplit('"task_id": "', 1)[1].split('"', 1)[0]
            payload = _bic_rewrite_payload(task_id)
        return ProviderResponse("codex", request.model, json.dumps(payload), {"fake": True}, request.reasoning_effort)


def _bic_unit(root: Path, base: Path, run_id: str, task_id: str, *, ol_text: str | None = None) -> Path:
    """Place the synthetic REWRITE task in one Run layout; ``ol_text`` replaces its conditional OL evidence."""
    manifest = json.loads(base.read_text(encoding="utf-8"))
    manifest.update(task_id=task_id, run_id=run_id)
    if ol_text is not None:
        evidence = root / f"greek-{run_id}.txt"
        evidence.write_text(ol_text, encoding="utf-8")
        manifest["conditional_reads"] = [{**manifest["conditional_reads"][0], "path": evidence.name, "sha256": sha256_file(evidence)}]
    task = storage_layout(root).system_root / "reuse-runs" / run_id / "tasks" / task_id
    task.mkdir(parents=True)
    (task / "ACT.md").write_text((base.parent / "ACT.md").read_text(encoding="utf-8"), encoding="utf-8")
    path = task / "task-manifest.json"
    atomic_write_json(path, manifest)
    return path


def _bic_pair(make_workspace, monkeypatch, *, ol_text: str | None = None):
    """Execute the REWRITE in Run A (staged), then return Run B's unit, the executor and A's result."""
    root = make_workspace(configured=True, qualification_status="VALIDATED")
    base = _synthetic_task(root, conditional=True)
    executor = _BicExecutor()
    monkeypatch.setattr("sage.llm_tasks.make_executor", lambda provider, settings: executor)
    config = load_ecosystem(root / "ecosystem.yml")
    first_manifest = _bic_unit(root, base, "RUN-A", "bic-rewrite-mat-aaaaaaaaaaaa")
    first = execute_task(config, task_manifest=first_manifest)
    (first_manifest.parent / "validation" / "submission.json").write_text(
        json.dumps({"status": "STAGED_VALIDATED"}) + "\n", encoding="utf-8"
    )
    second_manifest = _bic_unit(root, base, "RUN-B", "bic-rewrite-mat-bbbbbbbbbbbb", ol_text=ol_text)
    write_reuse_source(second_manifest.parent.parent.parent, source_run_id="RUN-A", reason="REPLACES_RUN")
    return config, executor, first, first_manifest, second_manifest


def test_bic_rewrite_replays_both_phases_when_nothing_changed(make_workspace, monkeypatch) -> None:
    """The first pass and the OL micro-check are both replayed; outputs match the earlier Run."""
    config, executor, first, first_manifest, manifest = _bic_pair(make_workspace, monkeypatch)
    assert (executor.first_pass, executor.micro) == (1, 1)

    second = execute_task(config, task_manifest=manifest)

    assert (executor.first_pass, executor.micro) == (1, 1)
    assert second["phase_count"] == 2 and second["reused_phases"] == 2
    assert second["conditional_evidence_used"] is True
    assert second["phase_model_input_sha256"] == first["phase_model_input_sha256"]
    assert second["reused_from"]["run_id"] == "RUN-A"
    for name in ("rewrite.usfm", "translation-challenges.json"):
        assert (manifest.parent / "output" / name).read_text(encoding="utf-8").count("phase2") == (
            first_manifest.parent / "output" / name
        ).read_text(encoding="utf-8").count("phase2")


def test_bic_rewrite_goes_live_from_the_first_changed_phase(make_workspace, monkeypatch) -> None:
    """Changed OL evidence leaves the first pass identical (replayed) but sends the micro-check to the model."""
    config, executor, first, _first_manifest, manifest = _bic_pair(
        make_workspace, monkeypatch, ol_text="different conditional OL evidence\n"
    )

    second = execute_task(config, task_manifest=manifest)

    assert (executor.first_pass, executor.micro) == (1, 2)
    assert second["reused_phases"] == 1
    assert second["phase_model_input_sha256"][0] == first["phase_model_input_sha256"][0]
    assert second["phase_model_input_sha256"][1] != first["phase_model_input_sha256"][1]


# --- NCA: accepted batch checkpoints imported from the earlier Run's task ----------------------------------


def _nca_session(package_root, tmp_path: Path, run_id: str, fingerprint: str, responses, *, reuse=(), contract=b"2.0"):
    """Return (session, tasks, store) for one NCA task folder of one Run."""
    from types import SimpleNamespace

    from sage.numbers.hybrid import PhaseSession
    from sage.numbers.replay import PhaseStore

    from tests.numbers.test_model_tasks import RecordedExecutor, model_tasks

    task_root = tmp_path / run_id / "tasks" / "nca-task"
    task_root.mkdir(parents=True)
    tasks = model_tasks(package_root, RecordedExecutor(list(responses)))
    store = PhaseStore(task_root, task_fingerprint=fingerprint)
    inputs = SimpleNamespace(
        policy_bytes=b"sealed policy", contract_components={"contract": contract},
        policy={"model_route": dict(tasks.route_snapshot)},
    )
    session = PhaseSession(inputs, tasks, store, tuple(reuse))
    tasks.configure_phase_execution(session.execute)
    return session, tasks, store


def test_nca_imports_an_identical_accepted_batch_without_a_model_call(package_root, tmp_path) -> None:
    """A replacement Run imports the earlier Run's accepted batch; its own store then replays it."""
    from tests.numbers.test_batch_extraction import batch_fixture, batch_response

    batch = batch_fixture()
    _session_a, tasks_a, store_a = _nca_session(package_root, tmp_path, "RUN-A", "a" * 64, [batch_response(batch)])
    accepted = tasks_a.extract_batch(batch, parsing_conventions={}).value.accepted
    assert len(tasks_a.attempts) == 1

    session_b, tasks_b, store_b = _nca_session(package_root, tmp_path, "RUN-B", "b" * 64, [], reuse=(store_a,))
    result = tasks_b.extract_batch(batch, parsing_conventions={})

    assert len(tasks_b.attempts) == 0
    assert result.value.accepted == accepted
    assert list(session_b.imported.values()) == ["RUN-A"]
    assert len(session_b.checkpoints) == 1 and len(session_b.reused) == 1
    # Imported evidence is now this Run's own accepted checkpoint.
    session_c, tasks_c, _store = _nca_session(package_root, tmp_path, "RUN-C", "c" * 64, [], reuse=(store_b,))
    tasks_c.extract_batch(batch, parsing_conventions={})
    assert len(tasks_c.attempts) == 0 and list(session_c.imported.values()) == ["RUN-B"]


def test_nca_changed_contract_calls_the_model(package_root, tmp_path) -> None:
    """A batch under a different sealed contract never imports the earlier checkpoint."""
    from tests.numbers.test_batch_extraction import batch_fixture, batch_response

    batch = batch_fixture()
    _session_a, tasks_a, store_a = _nca_session(package_root, tmp_path, "RUN-A", "a" * 64, [batch_response(batch)])
    tasks_a.extract_batch(batch, parsing_conventions={})

    session_b, tasks_b, _store = _nca_session(
        package_root, tmp_path, "RUN-B", "b" * 64, [batch_response(batch)], reuse=(store_a,), contract=b"2.1"
    )
    tasks_b.extract_batch(batch, parsing_conventions={})

    assert len(tasks_b.attempts) == 1
    assert session_b.imported == {}


def test_operator_proceed_on_a_stale_nca_snapshot_seals_a_reusing_replacement(make_workspace, monkeypatch) -> None:
    """NCA's P1 Proceed goes through its own sealing restart and records the abandoned Run as reuse source."""
    from tests.numbers.test_nca_tasks import _run

    root, _config, job, run = _run(make_workspace, monkeypatch)
    center = SageControlCenter(
        sage_root=root,
        settings_path=root / "ecosystem.yml",
        io=MenuIO(input_func=ScriptedInput(["1", ""]), output=io.StringIO()),
        skip_setup=True,
        dry_run_provider=True,
    )
    event = {"reason_code": "NCA_WIP_SNAPSHOT_STALE", "message": "The WIP changed after the Run was sealed."}

    _run_after, keep_going = center._decide_at_stop(job, run, event)

    assert keep_going is False
    replacement = center._replacement_run
    assert replacement is not None and replacement.run_id != run.run_id
    assert center.store.load_run(job, run.run_id).status == "ABANDONED"
    assert (replacement.root / "snapshot").is_dir()
    assert reuse_source(replacement.root)["source_run_id"] == run.run_id


# --- BIC: the existing-TARGET question is skipped when the commit would not change existing text ----------


TARGET_BOOK = "\\id MAT\n\\c 1\n\\v 1 Alpha beta.\n\\v 2 Gamma delta.\n"


def _bic_target_run(make_workspace, answers: list[str]):
    """Return a BIC Job and Run whose Paratext TARGET already has MAT 1:1-2 text, and a scripted center."""
    root = make_workspace(configured=True, qualification_status="VALIDATED")
    book = root.parent / "localdata" / "work" / "projects" / "usBOLx1" / "41MAT.SFM"
    book.parent.mkdir(parents=True, exist_ok=True)
    book.write_text(TARGET_BOOK, encoding="utf-8")
    store = JobStore(root, root / "ecosystem.yml")
    job = next(item for item in store.bootstrap_default_jobs() if item.tool == "bic")
    run = store.create_run(job, operation="bic", scope="MAT 1:1-2")
    center = SageControlCenter(
        sage_root=root,
        settings_path=root / "ecosystem.yml",
        io=MenuIO(input_func=ScriptedInput(answers), output=io.StringIO()),
        skip_setup=True,
        dry_run_provider=True,
    )
    return root, job, run, center, book


def _staged_task(run, name: str, operation: str, output: str, text: str) -> Path:
    """Write one BIC task with its candidate output for the TARGET question."""
    task = run.root / "tasks" / name
    (task / "output").mkdir(parents=True)
    (task / "output" / output).write_text(text, encoding="utf-8")
    path = task / "task-manifest.json"
    path.write_text(
        json.dumps({"task_id": name, "operation": operation, "scope": "MAT 1:1-2",
                    "expected_references": ["MAT 1:1", "MAT 1:2"]}) + "\n",
        encoding="utf-8",
    )
    return path


def test_target_text_replaced_lists_only_verses_whose_text_would_change(make_workspace) -> None:
    """Identical text changes nothing; a changed verse is listed; an unmergeable candidate is unknown."""
    from sage.bic_output import target_text_replaced

    root, job, _run, _center, _book = _bic_target_run(make_workspace, [])
    target = load_ecosystem(root / "ecosystem.yml").project(job.output_project)
    same = "\\c 1\n\\v 1 Alpha beta.\n\\v 2 Gamma delta.\n"
    changed = "\\c 1\n\\v 1 Alpha beta.\n\\v 2 Gamma epsilon.\n"
    assert target_text_replaced(target, "MAT 1:1-2", same) == []
    assert target_text_replaced(target, "MAT 1:1-2", changed) == ["MAT 1:2"]
    assert target_text_replaced(target, "MAT 1:1-2", "no verses here") is None


def test_identical_rewrite_and_self_check_commit_without_the_question(make_workspace, monkeypatch) -> None:
    """A replacement Run committing the text TARGET already holds is never asked about it."""
    _root, job, run, center, _book = _bic_target_run(make_workspace, [])
    same = "\\c 1\n\\v 1 Alpha beta.\n\\v 2 Gamma delta.\n"
    rewrite = _staged_task(run, "rewrite-1", "rewrite", "rewrite.usfm", same)
    check = _staged_task(run, "check-1", "self_check", "self-check.usfm", same)
    calls: list[list[str]] = []
    monkeypatch.setattr(center, "controller", lambda _job, arguments: calls.append(arguments) or {"status": "COMMITTED"})

    assert center._confirm_target_replacement(job, run, rewrite) is True
    center._submit_task(job, run, check)

    assert [row[:2] for row in calls] == [["task", "submit"]]
    assert "already has different text" not in center.io.output.getvalue()
    assert not (run.root / "target-replacement-confirmed.json").exists()


def test_self_check_that_changes_target_text_asks_before_the_commit(make_workspace, monkeypatch) -> None:
    """An unchanged REWRITE defers the question; a SELF-CHECK that changes text asks, and a decline seals it."""
    _root, job, run, center, book = _bic_target_run(make_workspace, ["n", ""])
    rewrite = _staged_task(run, "rewrite-1", "rewrite", "rewrite.usfm", "\\c 1\n\\v 1 Alpha beta.\n\\v 2 Gamma delta.\n")
    check = _staged_task(run, "check-1", "self_check", "self-check.usfm", "\\c 1\n\\v 1 Alpha beta.\n\\v 2 Gamma epsilon.\n")
    calls: list[list[str]] = []
    monkeypatch.setattr(center, "controller", lambda _job, arguments: calls.append(arguments) or {"status": "COMMITTED"})

    assert center._confirm_target_replacement(job, run, rewrite) is True
    center._submit_task(job, run, check)

    assert calls == []
    output = " ".join(center.io.output.getvalue().split())
    assert "already has different text in 1 verse(s) of MAT 1:1-2: MAT 1:2" in output
    assert book.read_text(encoding="utf-8") == TARGET_BOOK
    assert center._task_state(check)[0] == "NOT_ASSESSED"
    # The decline holds for the rest of the Run: later scopes are declined without a second question.
    other = _staged_task(run, "rewrite-2", "rewrite", "rewrite.usfm", "\\c 1\n\\v 1 Omega.\n\\v 2 Gamma delta.\n")
    assert center._confirm_target_replacement(job, run, other) is False
    assert center.io.output.getvalue().count("already has different text") == 1


def test_operator_proceed_on_a_changed_nca_route_reseals_a_replacement_and_names_the_switch(
    make_workspace, monkeypatch
) -> None:
    """P4 for NCA: Proceed re-seals a replacement Run (reusing unchanged batches) and its report names the switch."""
    from sage.exception_reports import exceptions_for_run
    from tests.numbers.test_nca_tasks import _run

    root, _config, job, run = _run(make_workspace, monkeypatch)
    center = SageControlCenter(
        sage_root=root,
        settings_path=root / "ecosystem.yml",
        io=MenuIO(input_func=ScriptedInput(["1", ""]), output=io.StringIO()),
        skip_setup=True,
        dry_run_provider=True,
    )
    event = {"reason_code": "NCA_MODEL_ROUTE_CHANGED", "message": "NCA model contract changed after Run creation."}

    _run_after, keep_going = center._decide_at_stop(job, run, event)

    assert keep_going is False
    replacement = center._replacement_run
    assert replacement is not None and replacement.run_id != run.run_id
    assert center.store.load_run(job, run.run_id).status == "ABANDONED"
    assert reuse_source(replacement.root)["source_run_id"] == run.run_id
    [note] = [row for row in exceptions_for_run(replacement.root) if row.get("effect") == "CORRECTED"]
    assert note["code"] == "NCA_MODEL_ROUTE_CHANGED" and run.run_id in note["message"]
    assert "installed contract" in center.io.output.getvalue()
