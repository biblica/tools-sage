"""NCA menu positioning, real dispatch and independent check selection."""
from ..test_primary_workflow_menus import _center
import json
from types import SimpleNamespace
import pytest

from sage.nca_menu import choose_checks, choose_style


def test_nca_scope_prompt_retries_invalid_input_before_creating_run(make_workspace, monkeypatch):
    """A scope typo is corrected in the prompt and only the valid request is sealed."""
    from sage.nca import create_nca_job
    from sage.nca_menu import start_run
    from .test_nca_jobs import _prepare_nca_workspace, _route
    root = make_workspace(configured=True, qualification_status='VALIDATED')
    config, _ = _prepare_nca_workspace(root)
    _route(monkeypatch)
    job = create_nca_job(config, wip='usWIP', package_id='SYNTHETIC_NCA_REFERENCE_1')
    center, output = _center(root, '6', 'MAT 0', 'matthew 01')
    # This test stops at the execution boundary; CLI lifecycle is covered separately.
    monkeypatch.setattr('sage.nca_menu.continue_run', lambda _center, _job, run: run)
    start_run(center, job)
    run = center.store.active_run(job)
    assert run.scope == 'MAT 1'
    assert run.run_id.endswith('-001')
    assert 'Chapter must be positive' in output.getvalue()


@pytest.mark.parametrize('status', ['CANCELLED', 'UNKNOWN', 'FAILED', 'BLOCKED', None])
def test_incomplete_execution_never_submits(make_workspace, monkeypatch, status):
    """Only completed model execution may enter governed submission."""
    from sage.nca import create_nca_task
    from sage.nca_menu import continue_run
    from .test_nca_tasks import _run
    root, config, job, run = _run(make_workspace, monkeypatch)
    center, _ = _center(root)
    calls = []

    def controller(_job, arguments):
        """Create the sealed task for real; fake an incomplete execution outcome."""
        calls.append(arguments[1])
        if arguments[1] == 'create':
            task = create_nca_task(config, job_id=job.job_id, run_id=run.run_id, scope_value=run.scope)
            return {'manifest_path': task['task_manifest_path']}
        return {'status': status}

    center.controller = controller
    center.dry_run_provider = False
    continue_run(center, job, run)
    assert calls == ['create', 'execute']


def test_shared_nca_snapshot_and_frozen_tui_navigation(make_workspace):
    """Shared discovery serves NCA while the experimental TUI keeps its five entries."""
    from sage.ui_services import OperatorUIService
    from sage.tui import TOP_LEVEL_SECTIONS
    root = make_workspace(configured=True, qualification_status='VALIDATED')
    service = OperatorUIService(root=root, settings_path=root / 'ecosystem.yml')
    assert service.section_snapshot('nca')['jobs'] == []
    assert 'nca_job' in service.main_snapshot()
    assert len(TOP_LEVEL_SECTIONS) == 5
    assert TOP_LEVEL_SECTIONS[-1].view_id == 'configure'


def test_run_preflight_shows_reference_and_language_capability(make_workspace, monkeypatch):
    """Readiness reports scoped evidence without traversing a whole reference package."""
    from sage.nca_menu import show_preflight
    from .test_nca_jobs import _prepare_nca_workspace, _route
    from sage.nca import create_nca_job
    root = make_workspace(configured=True, qualification_status='VALIDATED')
    config, _ = _prepare_nca_workspace(root)
    _route(monkeypatch)
    job = create_nca_job(config, wip='usWIP', package_id='SYNTHETIC_NCA_REFERENCE_1')
    center, output = _center(root)
    show_preflight(center, job, {'preflight': {
        'language': 'en', 'script': 'Latn', 'indexed_coordinates': 1,
        'reference_expectations': ['MAT 1:1'], 'requested_scope': 'MAT 1:1'}})
    assert 'en; Latn' in output.getvalue()
    # coverage counters and batching stay in the preflight file, off the operator screen
    assert 'Indexed coordinates' not in output.getvalue()
    assert json.loads((job.controller_state_root / 'last-preflight.json').read_text())['indexed_coordinates'] == 1
    assert 'SQS: NOT_APPLIED' in output.getvalue()


def test_nca_reinitialization_uses_own_resource_contract(make_workspace, monkeypatch):
    """Recovery validates NCA prerequisites without entering another workflow initializer."""
    from sage.nca import create_nca_job
    from .test_nca_jobs import _prepare_nca_workspace
    root = make_workspace(configured=True, qualification_status='VALIDATED')
    config, _ = _prepare_nca_workspace(root)
    job = create_nca_job(config, wip='usWIP', package_id='SYNTHETIC_NCA_REFERENCE_1', style_selector='fixture-style/1')
    center, _ = _center(root)

    def unexpected(*_args, **_kwargs):
        """Fail if generic workspace initialization is dispatched for NCA."""
        pytest.fail('NCA recovery entered generic workspace initialization')

    monkeypatch.setattr(center, 'controller', unexpected)
    assert center.ensure_initialized(job, force=True)['state'] == 'READY'


def test_main_menu_places_nca_at_five_pcc_at_six_and_maintenance_at_seven(make_workspace):
    """Existing workflow keys remain stable while NCA occupies its approved slot."""
    root = make_workspace(configured=True, qualification_status='VALIDATED')
    center, output = _center(root, 'c')
    assert center.main_menu() == 'X'
    text = output.getvalue()
    assert '5. Number Consistency & Accuracy (NCA)' in text
    assert '6. Phrase Consistency Checker (PCC)' in text
    assert '7. SAGE Maintenance' in text
    assert 'NCA active Job:' in text
    assert '4. Source Text Correspondence (STC)' in text


def test_main_menu_dispatches_five_six_and_seven_to_correct_workflows(make_workspace, monkeypatch):
    """Displayed numbering and executed menu destinations agree."""
    root = make_workspace(configured=True, qualification_status='VALIDATED')
    center, output = _center(root)
    choices = iter(('5', '6', '7', 'X'))
    calls = []
    monkeypatch.setattr(center, 'main_menu', lambda: next(choices))
    monkeypatch.setattr(center, '_setup_model_probe', lambda *args, **kwargs: {'ready': True})
    monkeypatch.setattr(center, '_render_startup_report', lambda *args: None)
    monkeypatch.setattr(center, 'nca_menu', lambda: calls.append('nca'), raising=False)
    monkeypatch.setattr(center, 'pcc_menu', lambda: calls.append('pcc'))
    monkeypatch.setattr(center, 'system_configuration_menu', lambda: calls.append('maintenance'))
    assert center.run() == 0
    assert calls == ['nca', 'pcc', 'maintenance']


def test_each_check_toggles_independently_and_saved_defaults_restore(make_workspace):
    """Each check toggles alone, and restore returns to the saved defaults."""
    root = make_workspace(configured=True, qualification_status='VALIDATED')
    job = SimpleNamespace(profiles={'number_style': 'fixture/1'}, defaults={})
    center, output = _center(root, '2', '6')
    assert choose_checks(center, job) == {'number_accuracy': True, 'footnote_review': False}
    assert 'Number Style Profile: fixture/1' in output.getvalue()
    assert 'Number usage and presentation' not in output.getvalue()
    center, output = _center(root, '1', '2', '3', '6')
    assert all(choose_checks(center, job).values())


def test_all_off_cannot_start_and_cancellation_is_honored(make_workspace):
    """The menu keeps an all-OFF policy pending until corrected or cancelled."""
    root = make_workspace(configured=True, qualification_status='VALIDATED')
    job = SimpleNamespace(profiles={'number_style': 'fixture/1'}, defaults={})
    center, output = _center(root, '1', '2', '6', 'a')
    assert choose_checks(center, job) is None
    assert 'Enable at least one NCA check.' in output.getvalue()


def test_nca_workflow_menu_can_cancel_before_creating_any_job(make_workspace):
    """With no NCA Jobs the home goes straight to Add new; backing out creates nothing."""
    root = make_workspace(configured=True, qualification_status='VALIDATED')
    center, output = _center(root, 'a')
    center.nca_menu()
    assert 'Start new NCA review <WIP PROJECT>' in output.getvalue()
    assert center.store.discover('nca') == []


def test_single_compatible_profile_is_selected_from_project_language_namespace(make_workspace, tmp_path):
    """Project script comes from its configured language namespace during guide choice."""
    import yaml
    from sage.registry import load_ecosystem
    from sage.numbers.style import import_style_profile
    from .test_style import configured_profile
    root = make_workspace(configured=True, qualification_status='VALIDATED')
    config = load_ecosystem(root / 'ecosystem.yml')
    project = config.project('usWIP')
    raw = configured_profile()
    raw['profile'].update(language=project.language_code, script=config.language_profile(project.language_profile).script)
    source = tmp_path / 'profile.yml'
    source.write_text(yaml.safe_dump(raw))
    import_style_profile(config, source)
    center, output = _center(root, '1')
    assert choose_style(center, project) == 'fixture-en/1'
    assert 'Number Style Profile: fixture-en/1' in output.getvalue()


def test_resume_preflight_uses_one_task_before_execution(make_workspace, monkeypatch):
    """Resume displays the sealed plan and executes the same task without another prompt."""
    from sage.nca import create_nca_task
    from sage.nca_menu import continue_run
    from .test_nca_tasks import _run
    root, config, job, run = _run(make_workspace, monkeypatch)
    center, output = _center(root)
    center.dry_run_provider = False
    calls = []

    def controller(_job, arguments):
        """Record task identity and expose the dry-run sealed scope plan."""
        calls.append(arguments)
        if arguments[1] == 'create':
            task = create_nca_task(config, job_id=job.job_id, run_id=run.run_id, scope_value=run.scope)
            return {'manifest_path': task['task_manifest_path']}
        if '--dry-run' in arguments:
            return {'status': 'READY_TO_EXECUTE', 'provider': 'sealed-provider', 'model': 'sealed-model',
                'preflight': {'requested_scope': 'MAT 2:1', 'planned_extraction_calls': 2,
                    'input_ids': ['one', 'two'], 'blocked': {'two': 'OVERSIZED'},
                    'missing_owner_ids': ['missing:MAT 2:2'], 'protected_group_ids': ['bridge'],
                    'indexed_coordinates': 1, 'unindexed_coordinates': 1,
                    'reference_expectations': ['MAT 1:1'], 'scope_expansions': [],
                    'style_profile': {'selector': 'sealed-style/1'}, 'checks': {'number_accuracy': True},
                    'language': 'en', 'script': 'Latn', 'limitations': ['REFERENCE_GAP']}}
        return {'status': 'FAILED'}

    center.controller = controller
    continue_run(center, job, run)
    assert [args[1] for args in calls] == ['create', 'execute', 'execute']
    assert '--dry-run' in calls[1] and '--dry-run' not in calls[2]
    assert calls[1][3] == calls[2][3]
    for value in ('MAT 2:1', 'sealed-style/1', 'sealed-provider', 'OVERSIZED', 'REFERENCE_GAP',
                  'missing:MAT 2:2', 'Planning estimates', 'SQS: NOT_APPLIED'):
        assert value in output.getvalue()


@pytest.mark.parametrize('remaining', ['output', 'receipt'])
@pytest.mark.parametrize('damage', [None, 'unbacked', 'tampered'])
def test_menu_resume_recovers_partial_publication_only_through_authenticated_execution(
    make_workspace, monkeypatch, remaining, damage
):
    """Read-only preflight permits recoverable copies while execution authenticates publication."""
    from pathlib import Path
    from sage.cli import build_parser
    from sage.errors import ValidationError
    from sage.nca import create_nca_task, execute_nca_task
    from sage.nca_menu import continue_run
    from sage.numbers import replay
    from .test_nca_tasks import _run, _OfflineTasks

    root, config, job, run = _run(make_workspace, monkeypatch)
    task = create_nca_task(config, job_id=job.job_id, run_id=run.run_id, scope_value=run.scope)
    manifest = Path(task['task_manifest_path'])
    output = manifest.parent / 'output/model-evidence.json'
    receipt = manifest.parent / 'validation/llm-execution-receipt.json'
    publication = manifest.parent / 'validation/nca-phases/publication'
    monkeypatch.setattr('sage.numbers.model_tasks.NcaModelTasks', _OfflineTasks)
    write_bytes = replay.atomic_write_bytes

    def interrupt(destination, payload):
        """Leave the actual staged publication after its first canonical write."""
        write_bytes(destination, payload)
        if destination == output:
            raise RuntimeError('publication interrupted')

    monkeypatch.setattr(replay, 'atomic_write_bytes', interrupt)
    with pytest.raises(RuntimeError, match='publication interrupted'):
        execute_nca_task(config, manifest)
    monkeypatch.setattr(replay, 'atomic_write_bytes', write_bytes)
    before = (publication / 'output.json').read_bytes()
    if remaining == 'receipt':
        # The same authenticated publication can restore either missing final copy.
        receipt.write_bytes((publication / 'receipt.json').read_bytes())
        output.unlink()
    if damage == 'unbacked':
        (publication / 'manifest.json').unlink()
    elif damage == 'tampered':
        (publication / 'output.json').write_bytes(before + b' ')

    class NoCalls(_OfflineTasks):
        """Replay admitted phases without repeating any completion request."""

        def _execute_physical(self, *args, **kwargs):
            """Reject any physical call while recovering a prepared publication."""
            pytest.fail('unexpected recovery completion')

    def forbidden(*args, **kwargs):
        """Preflight cannot construct a provider even when recovery is pending."""
        pytest.fail('provider constructed during recovery preflight')

    monkeypatch.setattr('sage.numbers.model_tasks.NcaModelTasks', NoCalls)
    center, displayed = _center(root)
    center.dry_run_provider = False
    commands, results = [], []
    monkeypatch.setattr('sage.cli._print_json', results.append)

    def controller(_job, arguments):
        """Run actual CLI handlers in-process so offline transport remains observable."""
        commands.append(arguments)
        args = build_parser().parse_args(['--settings', str(root / 'ecosystem.yml'), '--json', *arguments])
        with monkeypatch.context() as attempt:
            if '--dry-run' in arguments:
                attempt.setattr('sage.numbers.model_tasks.NcaModelTasks', forbidden)
            assert args.handler(args) == 0
        if '--dry-run' in arguments:
            assert not (receipt if remaining == 'output' else output).exists()
        return results[-1]

    center.controller = controller
    if damage:
        with pytest.raises(ValidationError) as rejected:
            continue_run(center, job, run)
        if damage == 'unbacked':
            assert rejected.value.code == 'LLM_TASK_OUTPUT_NOT_EMPTY'
        else:
            assert 'Staged final bytes differ' in str(rejected.value)
        assert not (receipt if remaining == 'output' else output).exists()
        assert [args[1] for args in commands] == (['create', 'execute'] if damage == 'unbacked'
                                                  else ['create', 'execute', 'execute'])
    else:
        continue_run(center, job, run)
        assert output.read_bytes() == before
        assert receipt.is_file()
        assert 'NUMBERS / nca-numbers / VALIDATING' in displayed.getvalue()
        assert [args[1] for args in commands] == ['create', 'execute', 'execute', 'submit']
        assert commands[1][3] == commands[2][3] == commands[3][3]


def test_continue_on_finalized_task_publishes_before_marking_complete(monkeypatch):
    """RS-2: a FINALIZED task whose reports failed to publish is published on Continue, not just closed."""
    from sage.errors import ValidationError
    from sage.nca_menu import continue_run

    updates, calls = [], []
    run = SimpleNamespace(run_id='RUN-1')
    job = SimpleNamespace(job_id='NCA_JOB')
    store = SimpleNamespace(
        settings_path='settings.yml',
        load_run=lambda _job, run_id: run,
        update_run=lambda value, **fields: updates.append(fields) or value,
    )
    center = SimpleNamespace(
        store=store,
        io=SimpleNamespace(write=lambda _text: None, pause=lambda: None),
        _tasks_by_operation=lambda _run: {'numbers': [('task.json', {}, 'FINALIZED')]},
    )
    monkeypatch.setattr('sage.nca_menu.load_ecosystem', lambda _path: 'CONFIG')

    def finalize(config, *, job_id, run_id):
        """Record the finalize call instead of publishing."""
        calls.append((config, job_id, run_id))
        return {}

    monkeypatch.setattr('sage.nca.finalize_nca_run', finalize)
    continue_run(center, job, run)
    assert calls == [('CONFIG', 'NCA_JOB', 'RUN-1')]
    assert updates == [{'status': 'COMPLETE', 'current_stage': 'COMPLETE'}]

    def failing(config, *, job_id, run_id):
        """Fail publication the way a real finalize error would."""
        raise ValidationError('publication failed', code='NCA_RESULT_COVERAGE_INVALID')

    updates.clear()
    monkeypatch.setattr('sage.nca.finalize_nca_run', failing)
    with pytest.raises(ValidationError):
        continue_run(center, job, run)
    assert updates == []


def _terminated_center(states, *, launch_ok=True, submit_error=None):
    """A minimal menu stand-in for publish_terminated; ``states`` are successive task states."""
    calls, issues = [], []
    queue = list(states)

    def task_state(_path):
        """Return the next recorded task state, keeping the last one."""
        return (queue.pop(0) if len(queue) > 1 else queue[0]), {}

    def launch(_job, _run, path, **kwargs):
        """Record execution; refuse a preview gate (Terminate makes no model call)."""
        assert 'preview' not in kwargs
        calls.append(('execute', path))
        return launch_ok

    def submit(_job, run, path):
        """Record submission, optionally failing like a real controller."""
        calls.append(('submit', path))
        if submit_error is not None:
            raise submit_error
        return run

    run = SimpleNamespace(run_id='RUN-1')
    center = SimpleNamespace(
        store=SimpleNamespace(settings_path='settings.yml', load_run=lambda _job, _id: run),
        _tasks_by_operation=lambda _run: {'numbers': [('task.json', {}, 'CREATED')]} if states else {},
        _task_state=task_state,
        _launch_task=launch,
        _submit_task=submit,
        _record_execution_issue=lambda _job, _run, exc, pause: issues.append(exc.code),
    )
    return center, run, calls, issues


def test_terminate_publishes_the_partial_nca_result_without_asking():
    """Stop policy: Terminate executes the sealed task replay-only, then submits it to publish the report."""
    from sage.nca_menu import publish_terminated

    center, run, calls, issues = _terminated_center(['CREATED', 'OUTPUT_READY', 'FINALIZED'])
    assert publish_terminated(center, SimpleNamespace(job_id='NCA_JOB'), run) is True
    assert calls == [('execute', 'task.json'), ('submit', 'task.json')] and issues == []


def test_terminate_falls_back_to_the_exception_report_when_publication_fails():
    """No task, a failed execution, or a failed submission leave the Run with its exception report only."""
    from sage.errors import ValidationError
    from sage.nca_menu import publish_terminated

    job = SimpleNamespace(job_id='NCA_JOB')
    center, run, _calls, _issues = _terminated_center([])
    assert publish_terminated(center, job, run) is False
    center, run, calls, _issues = _terminated_center(['CREATED'], launch_ok=False)
    assert publish_terminated(center, job, run) is False and calls == [('execute', 'task.json')]
    error = ValidationError('route unknown', code='NCA_TERMINATED_ROUTE_UNKNOWN')
    center, run, _calls, issues = _terminated_center(['OUTPUT_READY'], submit_error=error)
    assert publish_terminated(center, job, run) is False and issues == ['NCA_TERMINATED_ROUTE_UNKNOWN']


def test_operator_redo_retires_a_corrupt_checkpoint_and_redoes_only_its_batch(make_workspace, monkeypatch):
    """Stop policy P3 for NCA (PO 2026-12-04): Proceed sets the damaged checkpoint aside and re-extracts it."""
    from pathlib import Path
    import shutil
    from sage.cli import build_parser
    from sage.exception_reports import exceptions_for_run
    from sage.nca import create_nca_task, execute_nca_task
    from .test_nca_tasks import _run, _OfflineTasks, _EmptyTransport

    calls = []

    class Counting(_EmptyTransport):
        """Count every physical extraction request."""

        def execute(self, request):
            """Record the batch, then answer like the offline transport."""
            calls.append(json.loads(request.prompt)['input']['batch_id'])
            return super().execute(request)

    class Tasks(_OfflineTasks):
        """Offline tasks whose transport counts calls."""

        def __init__(self, *args, **kwargs):
            """Open the offline tasks with the counting transport."""
            super().__init__(*args, **kwargs)
            self._executor = Counting()

    root, config, job, run = _run(make_workspace, monkeypatch)
    monkeypatch.setattr('sage.numbers.model_tasks.NcaModelTasks', Tasks)
    task = create_nca_task(config, job_id=job.job_id, run_id=run.run_id, scope_value=run.scope)
    manifest = Path(task['task_manifest_path'])
    execute_nca_task(config, manifest)
    first = len(calls)
    assert first >= 1
    # The final output was lost before submission and one accepted checkpoint was damaged.
    for relative in ('output/model-evidence.json', 'validation/llm-execution-receipt.json'):
        (manifest.parent / relative).unlink()
    shutil.rmtree(manifest.parent / 'validation/nca-phases/publication', ignore_errors=True)
    attempts = sorted((manifest.parent / 'validation/nca-phases/attempts').glob('*.json'))
    damaged = json.loads(attempts[0].read_text())
    damaged['artifact']['raw_response'] += ' '
    attempts[0].write_text(json.dumps(damaged))

    center, displayed = _center(root, '1')
    center.dry_run_provider = False
    results = []
    monkeypatch.setattr('sage.cli._print_json', results.append)
    monkeypatch.setattr(center, 'ensure_initialized', lambda *_args, **_kwargs: None)

    def controller(_job, arguments):
        """Run the real CLI handlers in-process."""
        args = build_parser().parse_args(['--settings', str(root / 'ecosystem.yml'), '--json', *arguments])
        assert args.handler(args) == 0
        return results[-1]

    center.controller = controller
    center.continue_run(job, run)
    text = ' '.join(displayed.getvalue().split())
    assert 'NCA_PHASE_CHECKPOINT_INVALID' in text and 'set the unusable evidence aside' in text
    assert len(calls) == first + 1
    assert center.store.load_run(job, run.run_id).status == 'COMPLETE'
    repairs = [row for row in exceptions_for_run(run.root) if row.get('effect') == 'CORRECTED']
    assert len(repairs) == 1 and '1 batch(es) are extracted again' in repairs[0]['message']
    quarantine = list((manifest.parent / 'validation/nca-phases/quarantine').glob('*/QUARANTINE.json'))
    assert len(quarantine) == 1
