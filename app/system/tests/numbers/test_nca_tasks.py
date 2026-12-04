"""NCA governed task creation, execution, submission, and finalization contracts."""
from __future__ import annotations

import json
from pathlib import Path
from threading import Event, Thread
from types import SimpleNamespace

import pytest

from sage.act_tasks import create_act_task, submit_act_task
from sage.errors import LockError, ValidationError
from sage.jobs import JobStore
from sage.llm_tasks import execute_task
from sage.nca import create_nca_job, create_nca_run, create_nca_task, finalize_nca_run
from sage.storage import storage_layout

from .test_nca_jobs import _prepare_nca_workspace, _route


from sage.numbers.model_tasks import NcaModelTasks as _RealModelTasks
from .fake_numbers import nums


class _OfflineTasks(_RealModelTasks):
    """Return conservative typed extraction without contacting a model provider."""

    route_snapshot = {
        "route_id": "nca-route-fixture",
        "provider": "codex",
        "model": "gpt-test",
        "reasoning_effort": "high",
        "capability_fingerprint": "1" * 64,
        "qualification_status": "QUALIFIED",
        "qualification_evidence_sha256": "2" * 64,
        "routing_policy_version": "fixture-1",
    }
    route_identity = {
        "route_id": "nca-route-fixture",
        "provider": "codex",
        "model_id": "gpt-test",
        "reasoning_id": "high",
        "capability_fingerprint": "1" * 64,
        "policy_version": "fixture-1",
        "routing_mode": "QUALIFIED",
        "qualification": "QUALIFIED",
        "evidence_sha256": "2" * 64,
        "routing_basis_sha256": "6" * 64,
        "selection_mode": "QUALIFIED_BEST",
        "provider_runtime_version": "fixture",
        "model_identity_strength": "EXACT",
    }

    def __init__(self, *_args, expected_route_id: str | None = None, **_kwargs) -> None:
        """Require execution to reopen the exact route sealed by the Run."""
        self._config = _args[0]
        self._timeout_seconds = 600
        self._attempts = []
        self._route = SimpleNamespace(identity=SimpleNamespace(provider='codex', model_id='gpt-test', reasoning_id='high', route_id='nca-route-fixture'),
            routing_mode='AUTOMATIC', qualification='QUALIFIED')
        self._provider_status = None
        self._executor = _EmptyTransport()
        if expected_route_id != "nca-route-fixture":
            raise AssertionError("execution did not pin the sealed route")


class _EmptyTransport:
    """Return recorded no-number extraction at the physical provider boundary."""

    def execute(self, request):
        """Keep canonical tests provider-free while producing real bytes and measurements."""
        from sage.executors.base import ProviderResponse
        payload = json.loads(request.prompt)['input']
        if payload['phase'] != 'EXTRACTION':
            raise ValidationError('offline fixture only supports EXTRACTION', code='NCA_MODEL_PROVIDER_FAILED')
        raw = {'schema_version': '1.0', 'phase': 'EXTRACTION', 'batch_id': payload['batch_id'],
            'work_units': [{'input_id': x['input_id'], 'status': 'COMPLETE', 'limitations': [], 'numbers': []} for x in payload['work_units']]}
        return ProviderResponse(provider='codex', content=json.dumps(raw), model='gpt-test', reasoning_effort='high', metadata={})


def _run(make_workspace, monkeypatch: pytest.MonkeyPatch):
    """Create one fully sealed NCA Job and Run with an offline route."""
    root = make_workspace(configured=True, qualification_status="VALIDATED")
    config, _style_bytes = _prepare_nca_workspace(root)
    _route(monkeypatch)
    job = create_nca_job(
        config,
        wip="usWIP",
        package_id="SYNTHETIC_NCA_REFERENCE_1",
        style_selector="fixture-style/1",
    )
    run = create_nca_run(config, job_id=job.job_id, scope_value="MAT 1")
    return root, config, job, run


def _add_indexed_row(
    package_root: Path, *, book: str, chapter: int, verse: int,
    ol_text: str, ol_values: str, niv_text: str, niv_values: str,
) -> None:
    """Extend one already-copied workspace reference package with one more indexed row.

    Mutates only the caller's own temp-workspace copy of the fixture package -- never the
    committed source fixture -- so it never affects any other test's reference data.
    """
    import csv
    import hashlib
    import json as json_module

    ol_ref = f"{book} {chapter}:{verse}"

    def add_row(name: str, row: dict[str, str]) -> None:
        """Append one row to the named reference table in this workspace copy."""
        path = package_root / "reference" / name
        with path.open(encoding="utf-8-sig", newline="") as source:
            rows = list(csv.DictReader(source, delimiter="\t"))
            fields = list(rows[0].keys())
        rows.append(row)
        with path.open("w", encoding="utf-8", newline="") as target:
            writer = csv.DictWriter(target, fieldnames=fields, delimiter="\t", lineterminator="\n")
            writer.writeheader()
            writer.writerows(rows)

    add_row("SAGE_NUMBERS_OPERATOR_VALIDATION_INDEX.tsv", {
        "BK": book, "CH": str(chapter), "VS": str(verse), "OL_REF": ol_ref, "LANG": "GRK",
        "OL_TEXT": ol_text, "OL_VALUES": ol_values, "NIV_TEXT": niv_text, "NIV_VALUES": niv_values,
        "MATCH_STATUS": "PASS_EXACT", "VARIANT_CLASS": "NONE", "SCHOLARSHIP_STATUS": "",
        "TARGET_DEFAULT": f"OL: {ol_values}",
        "TARGET_VALIDATION_RULE": "PASS when target semantic numeric value(s) equal OL; NIV confirms the same value(s).",
        "ALT_READING_STATUS": "NONE", "FOOTNOTE_IF_TARGET_FOLLOWS_OL": "NONE",
        "FOOTNOTE_IF_TARGET_FOLLOWS_ALT": "N/A", "OPERATOR_GUIDANCE": "Use OL",
        "TEXTUAL_CRITICAL_NOTE": "No textual-critical issue is registered.",
        "SOURCE_IDS": "SRC-1", "SOURCE_URLS": "https://example.test/source",
    })
    add_row("canonical_number_index.tsv", {
        "BK": book, "CH": str(chapter), "VS": str(verse), "OL_REF": ol_ref, "LANG": "GRK",
        "OL_TEXT": ol_text, "OL_VALUES": ol_values, "NIV_TEXT": niv_text, "NIV_VALUES": niv_values,
        "AUTHORITY_BASIS": "OL_PRIMARY_NUMERIC", "MATCH_STATUS": "PASS_EXACT",
        "VARIANT_CLASS": "NONE", "SCHOLARSHIP_STATUS": "",
        "TEXTUAL_CRITICAL_NOTE": "No textual-critical issue is registered.",
    })
    add_row("ol_expression_audit.tsv", {
        "OL_REF": ol_ref, "LANG": "GRK", "EXPR_NO": "1", "TOKEN_POS": "1",
        "SOURCE_EXPRESSION": ol_text.split()[0], "DIGIT_VALUE": ol_values,
        "ORIGIN": "TEST", "OL_TEXT": ol_text,
    })
    handover_path = package_root / "HANDOVER_VERIFICATION.json"
    handover = json_module.loads(handover_path.read_text(encoding="utf-8"))
    handover["operator_index_rows"] += 1
    handover["ol_expression_rows"] += 1
    handover_path.write_text(json_module.dumps(handover, indent=2) + "\n", encoding="utf-8")

    manifest_path = package_root / "FILE_MANIFEST.json"
    manifest = json_module.loads(manifest_path.read_text(encoding="utf-8"))
    inventory = []
    for row in manifest["files"]:
        payload = (package_root / row["path"]).read_bytes()
        inventory.append({**row, "bytes": len(payload), "sha256": hashlib.sha256(payload).hexdigest()})
    manifest["files"] = inventory
    manifest_path.write_text(json_module.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    paths = [manifest_path, *(package_root / row["path"] for row in inventory)]
    lines = [
        f"{hashlib.sha256(path.read_bytes()).hexdigest()}  ./{path.relative_to(package_root).as_posix()}"
        for path in paths
    ]
    (package_root / "CHECKSUMS.sha256").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _run_with_extra_indexed_verse(
    make_workspace, monkeypatch: pytest.MonkeyPatch, *,
    book: str = "MAT", chapter: int = 1, verse: int = 2,
    ol_text: str = "two men", ol_values: str = "2", niv_text: str = "two men", niv_values: str = "2",
):
    """Create one sealed NCA Job/Run whose reference package indexes one extra coordinate.

    Only this call's own temp workspace copy is extended -- the committed
    SYNTHETIC_NCA_REFERENCE_1 fixture on disk, and every other test using the plain
    `_run()` helper, are completely unaffected.
    """
    root = make_workspace(configured=True, qualification_status="VALIDATED")
    config, _style_bytes = _prepare_nca_workspace(root)
    _route(monkeypatch)
    package_root = storage_layout(root).resources_root / "numbers/SYNTHETIC_NCA_REFERENCE_1"
    _add_indexed_row(
        package_root, book=book, chapter=chapter, verse=verse,
        ol_text=ol_text, ol_values=ol_values, niv_text=niv_text, niv_values=niv_values,
    )
    job = create_nca_job(
        config,
        wip="usWIP",
        package_id="SYNTHETIC_NCA_REFERENCE_1",
        style_selector="fixture-style/1",
    )
    run = create_nca_run(config, job_id=job.job_id, scope_value="MAT 1")
    return root, config, job, run


def test_create_nca_task_is_idempotent_and_registers_exact_sealed_coverage(
    make_workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Repeated creation returns one immutable manifest and one Run ledger entry."""
    _root, config, job, run = _run(make_workspace, monkeypatch)

    first = create_nca_task(config, job_id=job.job_id, run_id=run.run_id, scope_value="MAT 1")
    second = create_nca_task(config, job_id=job.job_id, run_id=run.run_id, scope_value="matthew 01")

    assert first["task_manifest_path"] == second["task_manifest_path"]
    path = Path(str(first["task_manifest_path"]))
    manifest = json.loads(path.read_text(encoding="utf-8"))
    assert manifest["workflow"] == "nca"
    assert manifest["operation"] == "numbers"
    assert manifest["allowed_writes"] == ["output/model-evidence.json"]
    assert manifest["expected_unit_ids"]
    assert len(manifest["expected_unit_ids"]) == len(set(manifest["expected_unit_ids"]))
    reopened = JobStore(config.root, config.settings_path).load_run(job, run.run_id)
    assert reopened.task_manifests == (str(path.resolve()),)


def test_nca_task_creation_rejects_scope_or_sealed_input_drift(
    make_workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Task creation never broadens the Run request or reads a damaged Run snapshot."""
    _root, config, job, run = _run(make_workspace, monkeypatch)

    with pytest.raises(ValidationError) as scope_error:
        create_nca_task(config, job_id=job.job_id, run_id=run.run_id, scope_value="MAT 1:1")
    assert scope_error.value.code == "NCA_TASK_SCOPE_MISMATCH"

    policy = run.root / "check-policy.json"
    policy.write_bytes(policy.read_bytes() + b" ")
    with pytest.raises(ValidationError):
        create_nca_task(config, job_id=job.job_id, run_id=run.run_id, scope_value="MAT 1")


def test_shared_task_creation_dispatches_nca_before_analysis_project_rules(
    make_workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The low-level ACT route accepts NCA without a REFERENCE or RTC semantics."""
    _root, config, job, run = _run(make_workspace, monkeypatch)

    created = create_act_task(
        config,
        workflow="nca",
        operation="numbers",
        output_project_id="usWIP",
        contemporary_source_id=None,
        scope_value="MAT 1",
        job_id=job.job_id,
        run_id=run.run_id,
    )

    assert created["workflow"] == "nca"
    assert created["contemporary_source"] is None
    assert created["original_language_sources"] == []


def test_shared_execute_submit_and_finalize_use_nca_result_contract(
    make_workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Shared ACT dispatch produces, validates, and publishes one NCA machine result."""
    _root, config, job, run = _run(make_workspace, monkeypatch)
    created = create_nca_task(config, job_id=job.job_id, run_id=run.run_id, scope_value="MAT 1")
    path = Path(str(created["task_manifest_path"]))
    monkeypatch.setattr("sage.numbers.model_tasks.NcaModelTasks", _OfflineTasks)

    executed = execute_task(config, task_manifest=path)
    submitted = submit_act_task(config, path)
    finalized = finalize_nca_run(config, job_id=job.job_id, run_id=run.run_id)

    assert executed["status"] == "EXECUTED"
    assert executed["provider"] == "codex"
    assert submitted["status"] == "FINALIZED"
    assert submitted["validation"]["format"] == "NCA_NUMBERS_RESULT_1.0"
    resumed = execute_task(config, task_manifest=path)
    assert resumed["status"] == "EXECUTED"
    result = Path(str(finalized["result_path"]))
    report = Path(str(finalized["report_path"]))
    assert result.is_file() and report.is_file()
    assert "SQS confidence checks have not been applied" in report.read_text(encoding="utf-8")
    reopened = JobStore(config.root, config.settings_path).load_run(job, run.run_id)
    assert reopened.status == "COMPLETE"
    assert reopened.result == "DONE"


def test_execution_replays_sealed_style_and_policy_after_live_job_changes(
    make_workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Live editable Job defaults and style bytes cannot alter an already sealed Run."""
    _root, config, job, run = _run(make_workspace, monkeypatch)
    created = create_nca_task(
        config, job_id=job.job_id, run_id=run.run_id, scope_value=run.scope
    )
    live_style = storage_layout(config.root).styleguides_root / "numbers/fixture-style/1.yml"
    live_style.unlink()
    store = JobStore(config.root, config.settings_path)
    store.revise_job(
        job,
        defaults={
            "checks": {
                "number_accuracy": True,
                "footnote_review": False,
            }
        },
    )
    monkeypatch.setattr("sage.numbers.model_tasks.NcaModelTasks", _OfflineTasks)

    executed = execute_task(config, task_manifest=Path(str(created["task_manifest_path"])))
    output = json.loads(
        (Path(str(created["task_manifest_path"])).parent / "output/model-evidence.json").read_text(
            encoding="utf-8"
        )
    )

    assert executed["status"] == "EXECUTED"
    assert output["check_policy"]["checks"] == {
        "number_accuracy": True,
        "footnote_review": True,
    }


def test_submit_rejects_model_evidence_or_execution_receipt_tamper(
    make_workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """NCA submission retains shared output and execution receipt integrity checks."""
    _root, config, job, run = _run(make_workspace, monkeypatch)
    created = create_nca_task(config, job_id=job.job_id, run_id=run.run_id, scope_value="MAT 1")
    path = Path(str(created["task_manifest_path"]))
    monkeypatch.setattr("sage.numbers.model_tasks.NcaModelTasks", _OfflineTasks)
    execute_task(config, task_manifest=path)
    evidence = path.parent / "output/model-evidence.json"
    evidence.write_bytes(evidence.read_bytes() + b" ")

    with pytest.raises(ValidationError) as caught:
        submit_act_task(config, path)
    assert caught.value.code == "EXECUTION_RECEIPT_OUTPUT_MISMATCH"


def test_execute_rejects_full_route_drift_before_any_model_phase(
    make_workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A matching route ID cannot conceal changed provider-model route fields."""
    _root, config, job, run = _run(make_workspace, monkeypatch)
    created = create_nca_task(
        config, job_id=job.job_id, run_id=run.run_id, scope_value="MAT 1"
    )

    class DriftedTasks(_OfflineTasks):
        """Expose an adversarial live snapshot with one changed model field."""

        route_snapshot = {**_OfflineTasks.route_snapshot, "model": "different-model"}
        calls = 0

        def extract(self, *args, **kwargs):
            """Record any forbidden phase call after route drift."""
            type(self).calls += 1
            return super().extract(*args, **kwargs)

    monkeypatch.setattr("sage.numbers.model_tasks.NcaModelTasks", DriftedTasks)

    with pytest.raises(ValidationError) as caught:
        execute_task(config, task_manifest=Path(str(created["task_manifest_path"])))

    assert caught.value.code == "NCA_MODEL_ROUTE_CHANGED"
    assert DriftedTasks.calls == 0


def test_unindexed_verse_numeral_is_flagged_without_a_model_call(
    make_workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A digit numeral in a verse the source has no number for is a FAIL (NUMBER_NOT_IN_SOURCE).

    SAGE reads it locally: unindexed verses are never sent for model extraction, so even a
    transport that would supply numeral evidence here is never invoked for them.
    """
    _root, config, job, run = _run(make_workspace, monkeypatch)
    created = create_nca_task(
        config, job_id=job.job_id, run_id=run.run_id, scope_value="MAT 1"
    )

    class NumberTransport(_EmptyTransport):
        """Supply literal numeral evidence at the actual extraction transport boundary."""

        def execute(self, request):
            """Bind the observed numeral in the unindexed fixture to its exact local span."""
            from dataclasses import replace
            response = super().execute(request)
            payload = json.loads(request.prompt)['input']
            raw = json.loads(response.content)
            for supplied, returned in zip(payload['work_units'], raw['work_units']):
                if 'Verse 2.' in supplied['text']:
                    returned['numbers'] = nums(['2'], '2')
            return replace(response, content=json.dumps(raw))

    class UnindexedTasks(_OfflineTasks):
        """Use the real phase validator for an unindexed numeral."""

        def __init__(self, *args, **kwargs):
            """Replace only the external transport with recorded literal evidence."""
            super().__init__(*args, **kwargs)
            self._executor = NumberTransport()

    monkeypatch.setattr("sage.numbers.model_tasks.NcaModelTasks", UnindexedTasks)
    path = Path(str(created["task_manifest_path"]))
    execute_task(config, task_manifest=path)
    submitted = submit_act_task(config, path)
    document = json.loads(Path(str(submitted["result_path"])).read_text(encoding="utf-8"))

    verse_two = next(
        group for group in document["groups"] if group["target_references"] == ["MAT 1:2"]
    )
    assert verse_two["comparison"]["outcome"] == "FAIL"
    assert verse_two["comparison"]["review_context"]["kind"] == "NUMBER_NOT_IN_SOURCE"
    assert any(finding["kind"] == "NUMBER_NOT_IN_SOURCE" for finding in document["findings"])


def test_unindexed_verse_is_screened_locally_without_reducing_coverage(
    make_workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unindexed verse needs no model call; its digit numerals are read locally (the fixture
    verse "Verse 2." carries one) and coverage stays complete."""
    _root, config, job, run = _run(make_workspace, monkeypatch)
    created = create_nca_task(
        config, job_id=job.job_id, run_id=run.run_id, scope_value="MAT 1"
    )
    path = Path(str(created["task_manifest_path"]))
    monkeypatch.setattr("sage.numbers.model_tasks.NcaModelTasks", _OfflineTasks)

    execute_task(config, task_manifest=path)
    submitted = submit_act_task(config, path)
    document = json.loads(Path(str(submitted["result_path"])).read_text(encoding="utf-8"))

    verse_two = next(
        group for group in document["groups"] if group["target_references"] == ["MAT 1:2"]
    )
    assert verse_two["comparison"]["outcome"] == "FAIL"
    assert verse_two["extraction"]["surfaces"] == ["2"]
    # Not-indexed verses are a coverage fact, not an evidence gap.
    assert document["coverage"]["coverage"] != "PARTIAL"


def test_concurrent_execution_invokes_one_provider_pipeline(
    make_workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A task-scoped lock prevents two callers from consuming model evidence twice."""
    _root, config, job, run = _run(make_workspace, monkeypatch)
    created = create_nca_task(
        config, job_id=job.job_id, run_id=run.run_id, scope_value="MAT 1"
    )
    path = Path(str(created["task_manifest_path"]))
    entered = Event()
    release = Event()

    class BlockingTasks(_OfflineTasks):
        """Pause the first phase so another executor reaches the same task lock."""

        instances = 0

        def __init__(self, *args, **kwargs) -> None:
            """Count provider pipelines constructed inside the execution lock."""
            type(self).instances += 1
            super().__init__(*args, **kwargs)

        def _execute_physical(self, *args, **kwargs):
            """Hold the provider boundary open until the competing call is rejected."""
            entered.set()
            assert release.wait(timeout=10)
            return super()._execute_physical(*args, **kwargs)

    monkeypatch.setattr("sage.numbers.model_tasks.NcaModelTasks", BlockingTasks)
    completed: list[object] = []
    failures: list[BaseException] = []

    def execute_first() -> None:
        """Capture the first executor result without hiding thread failures."""
        try:
            completed.append(execute_task(config, task_manifest=path))
        except BaseException as exc:  # pragma: no cover - asserted below
            failures.append(exc)

    worker = Thread(target=execute_first)
    worker.start()
    assert entered.wait(timeout=10)
    try:
        with pytest.raises(LockError):
            execute_task(config, task_manifest=path)
    finally:
        release.set()
        worker.join(timeout=10)

    assert not worker.is_alive()
    assert failures == []
    assert len(completed) == 1
    assert BlockingTasks.instances == 1


def test_finalize_rejects_changed_task_result_after_submission(
    make_workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A report retry cannot publish a schema-valid replacement of accepted evidence."""
    _root, config, job, run = _run(make_workspace, monkeypatch)
    created = create_nca_task(
        config, job_id=job.job_id, run_id=run.run_id, scope_value="MAT 1"
    )
    path = Path(str(created["task_manifest_path"]))
    monkeypatch.setattr("sage.numbers.model_tasks.NcaModelTasks", _OfflineTasks)
    execute_task(config, task_manifest=path)

    import sage.nca_reporting as reporting

    renderer = reporting.render_nca_report

    def fail_render(*_args, **_kwargs):
        """Leave the finalized task intact while simulating report publication failure."""
        raise RuntimeError("fixture report failure")

    monkeypatch.setattr(reporting, "render_nca_report", fail_render)
    with pytest.raises(RuntimeError, match="fixture report failure"):
        submit_act_task(config, path)

    accepted_path = path.parent / "validation/numbers-result.json"
    accepted = json.loads(accepted_path.read_text(encoding="utf-8"))
    accepted["provenance"]["job_id"] = "NCA-tampered"
    accepted_path.write_text(json.dumps(accepted), encoding="utf-8")
    monkeypatch.setattr(reporting, "render_nca_report", renderer)

    with pytest.raises(ValidationError) as caught:
        finalize_nca_run(config, job_id=job.job_id, run_id=run.run_id)
    assert caught.value.code == "ACT_INPUT_STALE"


def test_finalize_repairs_changed_published_result_and_report(
    make_workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Completed Run retries regenerate publication from receipt-bound task evidence."""
    _root, config, job, run = _run(make_workspace, monkeypatch)
    created = create_nca_task(
        config, job_id=job.job_id, run_id=run.run_id, scope_value="MAT 1"
    )
    path = Path(str(created["task_manifest_path"]))
    monkeypatch.setattr("sage.numbers.model_tasks.NcaModelTasks", _OfflineTasks)
    execute_task(config, task_manifest=path)
    submitted = submit_act_task(config, path)
    result_path = Path(str(submitted["result_path"]))
    report_path = Path(str(submitted["report_path"]))
    original_result = result_path.read_bytes()
    original_report = report_path.read_bytes()
    JobStore(config.root, config.settings_path).revise_job(
        job,
        reporting={"primary_language": "fr", "secondary_language": None},
    )
    changed = json.loads(original_result)
    changed["provenance"]["job_id"] = "NCA-tampered"
    result_path.write_text(json.dumps(changed), encoding="utf-8")
    report_path.write_text("tampered report", encoding="utf-8")

    finalized = finalize_nca_run(config, job_id=job.job_id, run_id=run.run_id)

    assert finalized["status"] == "COMPLETE"
    assert result_path.read_bytes() == original_result
    assert report_path.read_bytes() == original_report


def test_abandoned_run_task_cannot_execute_after_restart(
    make_workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An explicit stale manifest cannot execute beside its replacement Run."""
    _root, config, job, run = _run(make_workspace, monkeypatch)
    created = create_nca_task(
        config, job_id=job.job_id, run_id=run.run_id, scope_value="MAT 1"
    )
    store = JobStore(config.root, config.settings_path)
    store.restart_run(job, run)

    class CountingTasks(_OfflineTasks):
        """Detect any provider construction for the abandoned task."""

        instances = 0

        def __init__(self, *args, **kwargs) -> None:
            """Count forbidden task router construction."""
            type(self).instances += 1
            super().__init__(*args, **kwargs)

    monkeypatch.setattr("sage.numbers.model_tasks.NcaModelTasks", CountingTasks)

    with pytest.raises(ValidationError) as caught:
        execute_task(config, task_manifest=Path(str(created["task_manifest_path"])))

    assert caught.value.code == "NCA_RUN_NOT_ACTIVE"
    assert CountingTasks.instances == 0


def test_abandoned_run_without_task_cannot_create_or_publish_one(
    make_workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Task creation cannot revive an abandoned Run that never owned a task."""
    _root, config, job, run = _run(make_workspace, monkeypatch)
    store = JobStore(config.root, config.settings_path)
    replacement = store.restart_run(job, run)
    runtime = config.workflow("nca")

    with pytest.raises(ValidationError) as caught:
        create_nca_task(
            config,
            job_id=job.job_id,
            run_id=run.run_id,
            scope_value=run.scope,
        )

    assert caught.value.code == "NCA_RUN_NOT_ACTIVE"
    assert store.load_run(job, run.run_id).status == "ABANDONED"
    assert store.active_run(job).run_id == replacement.run_id
    assert list(runtime.output_root.rglob("task-manifest.json")) == []


def test_restart_cannot_overtake_inflight_task_execution(
    make_workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Restart fails while the old task holds its provider-to-publication lock."""
    root, config, job, run = _run(make_workspace, monkeypatch)
    created = create_nca_task(
        config, job_id=job.job_id, run_id=run.run_id, scope_value=run.scope
    )
    path = Path(str(created["task_manifest_path"]))
    entered = Event()
    release = Event()

    class BlockingTasks(_OfflineTasks):
        """Hold the provider phase open across the restart attempt."""

        def _execute_physical(self, *args, **kwargs):
            """Signal execution ownership and wait for the restart assertion."""
            entered.set()
            assert release.wait(timeout=10)
            return super()._execute_physical(*args, **kwargs)

    monkeypatch.setattr("sage.numbers.model_tasks.NcaModelTasks", BlockingTasks)
    completed: list[object] = []
    failures: list[BaseException] = []

    def execute_old() -> None:
        """Capture the old task result after restart is denied."""
        try:
            completed.append(execute_task(config, task_manifest=path))
        except BaseException as exc:  # pragma: no cover - asserted below
            failures.append(exc)

    worker = Thread(target=execute_old)
    worker.start()
    assert entered.wait(timeout=10)
    store = JobStore(root, root / "ecosystem.yml")
    try:
        with pytest.raises(LockError):
            store.restart_run(job, run)
    finally:
        release.set()
        worker.join(timeout=10)

    assert not worker.is_alive()
    assert failures == []
    assert len(completed) == 1
    assert [item.run_id for item in store.list_runs(job)] == [run.run_id]
    assert store.active_run(job).run_id == run.run_id


def test_finalize_publishes_both_sealed_report_languages(
    make_workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A bilingual Job publishes per-chapter RTC-layout reports from task-sealed languages."""
    root = make_workspace(configured=True, qualification_status="VALIDATED")
    config, _style_bytes = _prepare_nca_workspace(root)
    _route(monkeypatch)
    job = create_nca_job(
        config,
        wip="usWIP",
        package_id="SYNTHETIC_NCA_REFERENCE_1",
        style_selector="fixture-style/1",
    )
    store = JobStore(config.root, config.settings_path)
    job = store.revise_job(
        job,
        reporting={"primary_language": "en", "secondary_language": "fr"},
    )
    run = create_nca_run(config, job_id=job.job_id, scope_value="MAT 1")
    created = create_nca_task(
        config, job_id=job.job_id, run_id=run.run_id, scope_value="MAT 1"
    )
    path = Path(str(created["task_manifest_path"]))
    monkeypatch.setattr("sage.numbers.model_tasks.NcaModelTasks", _OfflineTasks)
    execute_task(config, task_manifest=path)

    submitted = submit_act_task(config, path)

    report_path = Path(str(submitted["report_path"]))
    assert submitted["report_languages"] == ["en", "fr"]
    # Per-chapter RTC layout under localdata/reports/<job>/<BOOK>/<CCC>/, never the Run work tree.
    assert report_path.parent == config.reports_root / job.job_id / "MAT" / "001"
    assert report_path.name == f"{run.run_id}_MAT-001_ACTION-REPORT.md"
    assert not report_path.is_relative_to(config.jobs_root)
    note_path = Path(str(submitted["operator_note_text_paths"][0]))
    assert note_path.name == f"{run.run_id}_MAT-001_OPERATOR-NOTE.txt" and note_path.is_file()
    assert Path(str(submitted["job_summary_path"])).name == "JOB-SUMMARY.md"
    style_report = Path(str(submitted["number_style_report_path"]))
    assert style_report.name == f"{run.run_id}_NUMBER-STYLE.md" and style_report.parent == config.reports_root / job.job_id
    assert style_report.read_text(encoding="utf-8").startswith("# Number style — ")
    assert Path(str(submitted["diagnostics_path"])).is_relative_to(run.root / "diagnostics")
    report = report_path.read_text(encoding="utf-8")
    assert report.startswith("# Number Consistency & Accuracy (NCA) — ")
    assert "Report languages: `en`; `fr`" in report
    sealed = report_path.read_bytes()
    current = store.load_job(job.job_id, tool="nca")
    store.revise_job(
        current,
        reporting={"primary_language": "en", "secondary_language": "ru"},
    )
    retried = finalize_nca_run(config, job_id=job.job_id, run_id=run.run_id)
    assert retried["report_languages"] == ["en", "fr"]
    assert Path(str(retried["report_path"])).read_bytes() == sealed


def test_nca_controller_checkpoint_declarations_do_not_expand_model_authority(make_workspace, monkeypatch):
    """New task controls declare private persistence while model writes stay bounded."""
    _root, config, job, run = _run(make_workspace, monkeypatch)
    task = create_nca_task(config, job_id=job.job_id, run_id=run.run_id, scope_value='MAT 1')
    manifest = json.loads(Path(task['task_manifest_path']).read_text())
    assert manifest['allowed_writes'] == ['output/model-evidence.json']
    assert set(manifest['controller_allowed_writes']) == {
        'validation/nca-phases/attempts/*.json', 'validation/nca-phases/ledger.json',
        'validation/nca-phases/publication/output.json', 'validation/nca-phases/publication/receipt.json',
        'validation/nca-phases/publication/manifest.json', 'validation/llm-execution-receipt.json',
        'validation/nca-phases/abandoned-publications/*/output.json',
        'validation/nca-phases/abandoned-publications/*/receipt.json',
        'validation/nca-phases/abandoned-publications/*/.output.json.*.tmp',
        'validation/nca-phases/abandoned-publications/*/.receipt.json.*.tmp',
        'validation/nca-phases/abandoned-publications/*/.manifest.json.*.tmp',
        'locks/nca-phases.lock', 'locks/nca-phases.lock.guard', 'locks/execution.lock.guard',
        'output/model-evidence.json', 'validation/nca-execution-failure.json'}
    assert not (Path(task['task_manifest_path']).parent / 'validation/nca-phases').exists()


def test_run_level_repairs_appear_in_every_nca_chapter_report(
    make_workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A repair noted on the Run (Run stop policy P3-P5) is listed under Repairs in the chapter reports."""
    from sage.exception_reports import record_repair

    _root, config, job, run = _run(make_workspace, monkeypatch)
    created = create_nca_task(config, job_id=job.job_id, run_id=run.run_id, scope_value="MAT 1")
    path = Path(str(created["task_manifest_path"]))
    monkeypatch.setattr("sage.numbers.model_tasks.NcaModelTasks", _OfflineTasks)
    record_repair(run.root, tool="nca", code="NCA_MODEL_ROUTE_CHANGED", message="Re-sealed to the installed contract.",
                  run_id=run.run_id, job_id=job.job_id, once=False)

    execute_task(config, task_manifest=path)
    submit_act_task(config, path)
    finalized = finalize_nca_run(config, job_id=job.job_id, run_id=run.run_id)

    paths = [Path(str(value)) for value in finalized.get("report_paths") or [finalized["report_path"]]]
    assert paths
    for report in paths:
        text = report.read_text(encoding="utf-8")
        assert "## Repairs" in text and "Re-sealed to the installed contract." in text


def test_unpublishable_chapter_report_is_listed_and_the_operator_decides(
    make_workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P6: a chapter that does not render is listed (Job summary, exception report) and the Run waits.

    The Run is not marked COMPLETE until the Operator chooses Proceed (noted on the Run); a repeated
    finalization records the chapter once.
    """
    from sage.exception_reports import exceptions_for_run, record_repair

    _root, config, job, run = _run(make_workspace, monkeypatch)
    created = create_nca_task(config, job_id=job.job_id, run_id=run.run_id, scope_value="MAT 1")
    path = Path(str(created["task_manifest_path"]))
    monkeypatch.setattr("sage.numbers.model_tasks.NcaModelTasks", _OfflineTasks)

    def broken(_report):
        """Fail to render every chapter report."""
        raise ValidationError("Chapter does not render", code="NCA_RESULT_FINDING_INVALID")

    monkeypatch.setattr("sage.nca_reporting.render_nca_action_report", broken)
    execute_task(config, task_manifest=path)
    with pytest.raises(ValidationError) as stopped:
        submit_act_task(config, path)
    assert stopped.value.code == "NCA_CHAPTER_REPORT_UNPUBLISHED"
    with pytest.raises(ValidationError):
        finalize_nca_run(config, job_id=job.job_id, run_id=run.run_id)

    store = JobStore(config.root, config.settings_path)
    assert store.load_run(job, run.run_id).status != "COMPLETE"
    summary = (config.reports_root / job.job_id / "JOB-SUMMARY.md").read_text(encoding="utf-8")
    assert "## Chapter reports not published" in summary
    assert "MAT 1: Chapter does not render (`NCA_RESULT_FINDING_INVALID`)" in summary
    flagged = [row for row in exceptions_for_run(run.root) if row.get("stage") == "REPORT"]
    assert len(flagged) == 1 and flagged[0]["coordinates"] == ["MAT 1"]

    record_repair(run.root, tool="nca", code="NCA_CHAPTER_REPORT_UNPUBLISHED", message="Operator chose Proceed.",
                  run_id=run.run_id, job_id=job.job_id, once=False)
    finalized = finalize_nca_run(config, job_id=job.job_id, run_id=run.run_id)

    assert finalized["status"] == "COMPLETE" and finalized["report_paths"] == []
    assert [row["scope"] for row in finalized["unpublished_chapters"]] == ["MAT 1"]
    assert store.load_run(job, run.run_id).status == "COMPLETE"


def test_failed_secondary_rendering_still_publishes_the_primary_report(
    make_workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P6 for report translation: when even the degraded translation record fails, the primary report ships."""
    root = make_workspace(configured=True, qualification_status="VALIDATED")
    config, _style_bytes = _prepare_nca_workspace(root)
    _route(monkeypatch)
    job = create_nca_job(config, wip="usWIP", package_id="SYNTHETIC_NCA_REFERENCE_1",
                         style_selector="fixture-style/1")
    store = JobStore(config.root, config.settings_path)
    job = store.revise_job(job, reporting={"primary_language": "en", "secondary_language": "fr"})
    run = create_nca_run(config, job_id=job.job_id, scope_value="MAT 1")
    created = create_nca_task(config, job_id=job.job_id, run_id=run.run_id, scope_value="MAT 1")
    path = Path(str(created["task_manifest_path"]))
    monkeypatch.setattr("sage.numbers.model_tasks.NcaModelTasks", _OfflineTasks)

    def unwritable(*_args, **_kwargs):
        """Fail even to write the degraded translation record."""
        raise OSError("disk full")

    monkeypatch.setattr("sage.report_translation.ensure_secondary_analysis_report_rendering", unwritable)
    execute_task(config, task_manifest=path)
    submitted = submit_act_task(config, path)

    assert submitted["status"] == "FINALIZED"
    assert JobStore(config.root, config.settings_path).load_run(job, run.run_id).status == "COMPLETE"
    report = Path(str(submitted["report_path"])).read_text(encoding="utf-8")
    assert report.startswith("# Number Consistency & Accuracy (NCA) — ")
