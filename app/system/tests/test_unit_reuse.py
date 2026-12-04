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
from sage.unit_reuse import model_input_fingerprint, readdress_response, reuse_source

from tests.test_authority_boundaries import _initialize
from tests.test_llm_harness import _fake_codex_status, _qualify_test_route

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


def test_fingerprint_ignores_run_and_task_identity_only() -> None:
    """Two Runs of the same input fingerprint equal; any other difference changes the fingerprint."""
    schema = {"type": "object"}
    first = model_input_fingerprint("run R-1 task R-1-T7 text", schema, task_id="R-1-T7", run_id="R-1")
    second = model_input_fingerprint("run R-2 task R-2-T9 text", schema, task_id="R-2-T9", run_id="R-2")
    changed = model_input_fingerprint("run R-2 task R-2-T9 TEXT", schema, task_id="R-2-T9", run_id="R-2")
    other_schema = model_input_fingerprint("run R-2 task R-2-T9 text", {"type": "array"}, task_id="R-2-T9", run_id="R-2")
    assert first == second
    assert len({first, changed, other_schema}) == 3


def test_readdress_response_names_the_replacement_task() -> None:
    """Only the envelope task id changes; a fenced response is replayed as its JSON body."""
    fenced = '```json\n{"task_id": "OLD", "files": {"a": 1}}\n```'
    assert json.loads(readdress_response(fenced, task_id="NEW")) == {"task_id": "NEW", "files": {"a": 1}}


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
    assert second["phase_count"] == 0
    assert second["provider_metadata"] == {"reused": True}
    assert second["model_input_sha256"] == first["model_input_sha256"]
    assert second["prompt_sha256"] != first["prompt_sha256"]
    assert second["reused_from"]["run_id"] == first_run.run_id
    assert second["reused_from"]["task_id"] == first["task_id"]
    assert second["reused_from"]["response_sha256"] == first["response_sha256"]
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
