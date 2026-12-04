"""Persistent workflow Jobs, active selections, Runs, and derived runtime configs."""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

import yaml

from .atomic import atomic_write_json, atomic_write_text
from .bic_output import ensure_generated_target_folder, generated_target_record, release_generated_target
from .config import load_json, load_yaml, require_mapping, require_string
from .errors import ConfigurationError, SageError, ValidationError
from .grammar import compatible_variant_ids
from .job_snapshots import capture_wip_snapshot, seal_run_snapshot, verify_wip_snapshot
from .locking import WorkspaceLock
from .registry import EcosystemConfig, load_ecosystem
from .references import scripture_scopes_equal, validate_scripture_scope
from .resource_mounts import apply_resource_mounts
from .project_inventory import (
    merge_registered_projects,
    registered_project_records,
    require_project_imported_at,
)
from .original_language_resources import apply_original_language_resources, active_ol_provenance
from .operator_overrides import load_effective_settings
from .external_access import READ_ONLY_SCRIPTURE, READ_WRITE_SCRIPTURE, READ_WRITE_TARGET
from .language_codes import canonical_language_tag
from .runtime_paths import validate_context_id
from .unit_reuse import REUSE_WORKFLOWS, write_reuse_source
from .state import append_event
from .progress import DEFAULT_JOB_PROGRESS_POLICY, validate_job_progress_policy
from .storage import StorageError, declare_governed_path, resolve_declared_path, resolve_persisted_path, storage_layout
from .workflow_identity import (
    ANALYSIS_WORKFLOWS,
    SNAPSHOT_WIP_WORKFLOWS,
    SUPPORTED_JOB_TOOLS,
    canonical_analysis_job_id,
    canonical_nca_job_id,
    canonical_pcc_job_id,
    runtime_workflow_id,
)

# Current runtime workflows plus the read-only legacy analysis adapter.
TOOL_IDS = ("bic", "rtc", "stc", "nca", "pcc", "saw")
PERSISTED_JOB_TOOLS = SUPPORTED_JOB_TOOLS
JOB_SCHEMA_VERSION = "1.0"
RUN_SCHEMA_VERSION = "1.0"
# Completed Runs: COMPLETE_WITH_EXCEPTIONS means some coordinates were reported NOT_ASSESSED.
RUN_COMPLETED_STATUSES = frozenset(
    {"COMPLETE", "COMPLETE_WITH_STRUCTURE_PROBLEMS", "COMPLETE_WITH_EXCEPTIONS"}
)
# TERMINATED: the Operator (or, with no Operator present, SAGE) ended the Run at a stop; finished work
# is kept and a partial report is published (TODO-20261203-001).
RUN_CLOSED_STATUSES = RUN_COMPLETED_STATUSES | {"ARCHIVED", "ABANDONED", "TERMINATED"}
_JOB_ID_RE = re.compile(
    r"^(?:(?:BIC|SAW|PCC)_[A-Za-z0-9][A-Za-z0-9._-]{1,190}"
    r"|(?:RTC|STC|NCA)-[A-Za-z0-9][A-Za-z0-9._-]{0,130}_[0-9]{8})$"
)
_NCA_CHECK_NAMES = {
    "number_accuracy",
    "footnote_review",
}
_RETIRED_NCA_CHECKS = {"presentation_consistency"}


def _validate_nca_defaults(value: Mapping[str, Any]) -> dict[str, Any]:
    """Require the exact editable NCA Job check-default contract."""
    if set(value) != {"checks"} or not isinstance(value.get("checks"), Mapping):
        raise ValidationError("NCA Job defaults require one checks mapping", code="NCA_CHECK_POLICY_INVALID")
    # A retired toggle (presentation_consistency, removed 2026-10) is ignored, not migrated.
    checks = {name: flag for name, flag in value["checks"].items() if name not in _RETIRED_NCA_CHECKS}
    if set(checks) != _NCA_CHECK_NAMES or any(type(checks[name]) is not bool for name in checks):
        raise ValidationError("NCA Job check defaults are invalid", code="NCA_CHECK_POLICY_INVALID")
    if not any(checks.values()):
        raise ValidationError("At least one NCA Job check default must be enabled", code="NCA_CHECK_POLICY_ALL_OFF")
    return {"checks": {name: checks[name] for name in sorted(checks)}}


PCC_DEFAULT_DISCOVERY = {
    "min_confirmed_same_sense_occurrences": 2,
    "min_ngram_tokens": 1,
    "max_ngram_tokens": 6,
}
PCC_DEFAULT_ANALYSIS = {
    "semantic_assistance": "OFF",
    "reverse_detection": "REVIEW_PROBABLE_ADDITIONS",
    "audit_level": "FULL",
}
PCC_RUN_OPERATIONS = frozenset({"terms", "check"})


def pcc_default_settings(target_language: str) -> dict[str, Any]:
    """Return the standard PCC Job defaults for one target language."""
    return {
        "target_language": target_language,
        "discovery": dict(PCC_DEFAULT_DISCOVERY),
        "analysis": dict(PCC_DEFAULT_ANALYSIS),
        "reference_list": None,
    }


def _validate_pcc_defaults(value: Mapping[str, Any]) -> dict[str, Any]:
    """Require the exact PCC Job defaults contract with a canonical target-language tag."""
    from .pcc.contracts import contract_errors

    value = {"reference_list": None, **dict(value)}  # Jobs from before reference lists pin nothing
    errors = contract_errors("job_defaults", value)
    if errors:
        raise ValidationError(
            f"PCC Job defaults are invalid: {errors[0]}",
            code="PCC_JOB_DEFAULTS_INVALID",
            details={"errors": errors},
        )
    discovery = dict(value["discovery"])
    if discovery["min_ngram_tokens"] > discovery["max_ngram_tokens"]:
        raise ValidationError(
            "PCC Job defaults: min_ngram_tokens exceeds max_ngram_tokens",
            code="PCC_JOB_DEFAULTS_INVALID",
        )
    return {
        "target_language": canonical_language_tag(str(value["target_language"]), "PCC target_language"),
        "discovery": discovery,
        "analysis": dict(value["analysis"]),
        "reference_list": dict(value["reference_list"]) if value["reference_list"] else None,
    }


def _validate_pcc_roles(job_id: str, bindings: Mapping[str, str]) -> None:
    """Reject one Project bound to two PCC roles (SOURCE, secondary SOURCE, WIP)."""
    bound = [bindings[key] for key in ("source", "secondary_source", "wip") if bindings.get(key)]
    if len(set(bound)) != len(bound):
        raise ValidationError(
            f"PCC Job {job_id} binds one Project to more than one role",
            code="PROJECT_ROLE_CONFLICT",
            next_action="Choose different Projects for the SOURCE, the secondary SOURCE and the WIP.",
            details={"bindings": dict(bindings)},
        )


def _pcc_job_identity(bindings: Mapping[str, str], defaults: Mapping[str, Any]) -> str:
    """Return the canonical PCC Job ID: the WIP when bound, otherwise the target language."""
    target = bindings.get("wip") or str(defaults.get("target_language") or "")
    return canonical_pcc_job_id(bindings["source"], target)


@dataclass(frozen=True)
class Job:
    """One persistent workflow Job with fixed SAGE Project bindings."""

    job_id: str
    tool: str
    display_name: str
    status: str
    bindings: dict[str, str]
    profiles: dict[str, str]
    defaults: dict[str, Any]
    progress_quantifier: dict[str, Any]
    primary_report_language: str
    secondary_report_language: str | None
    reporting_contract_persisted: bool
    configuration_revision: int
    wip_snapshot: dict[str, Any] | None
    root: Path
    manifest_path: Path
    controller_root: Path
    resources: dict[str, Any] = field(default_factory=dict)

    @property
    def runtime_settings_path(self) -> Path:
        """Return the controller-owned Job runtime settings outside operator-facing Job data."""
        return self.controller_root / "runtime.yml"

    @property
    def runtime_profile_path(self) -> Path:
        """Return the controller-owned Job workflow profile."""
        return self.controller_root / "profile.yml"

    @property
    def controller_state_root(self) -> Path:
        """Return the hidden controller state root for this Job."""
        return self.controller_root / "state"

    @property
    def runtime_tool(self) -> str:
        """Return the internal workflow adapter used to execute this Job."""
        return runtime_workflow_id(self.tool)

    @property
    def output_project(self) -> str:
        """Manage `output project` for Job-scoped state and storage."""
        if self.tool == "pcc":
            return self.bindings.get("wip") or self.bindings["source"]
        key = "generated_target" if self.tool == "bic" else "wip"
        return self.bindings[key]

    @property
    def contemporary_source(self) -> str | None:
        """Return the comparison Project when this workflow has one."""
        key = {"bic": "content_source", "pcc": "source"}.get(self.tool, "reference")
        return self.bindings.get(key)

    @property
    def lexical_donor(self) -> str | None:
        """Return the BIC lexical-donor resource when this is a BIC project."""
        return self.bindings.get("lexical_donor") if self.tool == "bic" else None


@dataclass(frozen=True)
class JobLoadIssue:
    """One expected Job loading problem that should remain visible to the operator."""

    job_id: str
    tool: str
    display_name: str
    status: str
    code: str
    message: str
    next_action: str | None
    details: dict[str, Any]
    manifest_path: Path


@dataclass(frozen=True)
class JobDiscoveryReport:
    """Valid Jobs plus independently collected expected loading problems."""

    jobs: tuple[Job, ...]
    issues: tuple[JobLoadIssue, ...]


@dataclass(frozen=True)
class Run:
    """One bounded operator execution owned by exactly one Job."""

    run_id: str
    tool: str
    job_id: str
    operation: str
    scope: str
    focus: str | None
    check_type: str | None
    status: str
    current_stage: str
    result: str | None
    result_reason: str | None
    task_manifests: tuple[str, ...]
    plan_path: str | None
    approved_work_plan_path: str | None
    created_utc: str
    updated_utc: str
    root: Path

    @property
    def manifest_path(self) -> Path:
        """Return the governed Run manifest."""
        return self.root / "run.json"

    @property
    def status_path(self) -> Path:
        """Manage `status path` for Job-scoped state and storage."""
        return self.root / "status.json"


def _utc_now() -> str:
    """Manage ` utc now` for Job-scoped state and storage."""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _safe_yaml(value: dict[str, Any]) -> str:
    """Manage ` safe yaml` for Job-scoped state and storage."""
    return yaml.safe_dump(value, sort_keys=False, allow_unicode=True)


def _validate_bound_code(value: str, label: str) -> str:
    """Validate one SAGE Project code before embedding it in a Job identity."""
    code = str(value).strip()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", code):
        raise ValidationError(f"{label} project code is not cross-platform safe: {value}")
    return code


def default_job_name(
    tool: str,
    output_project: str,
    source_project: str,
    lexical_donor: str | None = None,
) -> str:
    """Return the canonical binding-derived Job name."""
    normalized = tool.strip().lower()
    if normalized not in TOOL_IDS:
        raise ValidationError(f"Unsupported tool: {tool}")
    output = _validate_bound_code(output_project, "Output")
    source = _validate_bound_code(source_project, "Source")
    if normalized == "bic":
        if not lexical_donor:
            raise ValidationError("BIC Job identity requires one bound DONOR")
        donor = _validate_bound_code(lexical_donor, "Donor")
        return f"BIC_{source}-{donor}-{output}"
    return f"SAW_{output}-{source}"


def _validate_analysis_role_separation(job_id: str, bindings: dict[str, str]) -> None:
    """Reject one Project serving contradictory WIP and REFERENCE roles."""
    if bindings["wip"] != bindings["reference"]:
        return
    project_id = bindings["wip"]
    workflow = "RTC" if job_id.startswith("RTC-") else "legacy analysis"
    raise ValidationError(
        f"{workflow} Job {job_id} is invalid: WIP and REFERENCE both bind {project_id}; "
        "the two roles must use different Projects and require different runtime content states.",
        code="PROJECT_BINDING_ROLE_CONFLICT",
        next_action=(
            f"Choose or add a {workflow} Job that uses different SAGE Projects for WIP and REFERENCE, "
            "then open the Job again."
        ),
        details={
            "project_id": project_id,
            "conflicting_roles": ["WIP", "REFERENCE"],
        },
    )


def _binding_contract(tool: str) -> tuple[set[str], set[str]]:
    """Return required and optional persisted bindings for one Job workflow."""
    contracts = {
        "bic": (
            {"content_source", "lexical_donor", "generated_target"},
            {"original_language_greek", "original_language_hebrew"},
        ),
        "saw": (
            {"wip", "reference"},
            {"original_language_greek", "original_language_hebrew"},
        ),
        "rtc": ({"wip", "reference"}, set()),
        "stc": ({"wip"}, set()),
        "nca": ({"wip"}, set()),
        "pcc": ({"source"}, {"secondary_source", "wip"}),
    }
    try:
        required, optional = contracts[tool]
    except KeyError as exc:
        raise ValidationError(f"Unsupported tool: {tool}") from exc
    return set(required), set(optional)



def _resource_slug(project_id: str) -> str:
    """Display slug helper; never use this to construct Job identity."""
    normalized = re.sub(r"[^A-Za-z0-9]+", "-", project_id).strip("-")
    return normalized or project_id

def _relative_from(path: Path, target: Path) -> str:
    """Manage ` relative from` for Job-scoped state and storage."""
    return Path(os.path.relpath(target.resolve(), path.resolve())).as_posix()


class JobStore:
    """Manage Job manifests, active pointers, Runs, and derived configs."""

    def __init__(self, sage_root: Path, settings_path: Path | None = None) -> None:
        """Manage `  init  ` for Job-scoped state and storage."""
        self.sage_root = sage_root.expanduser().resolve()
        self.settings_path = (settings_path or self.sage_root / "ecosystem.yml").expanduser().resolve()
        self.storage = storage_layout(self.sage_root, create=True)
        self.jobs_root = self.storage.jobs_root
        self.state_root = self.storage.state_root
        self.controller_jobs_root = self.storage.system_root / "jobs"
        self.active_jobs_path = self.state_root / "active-jobs.json"
        self.last_run_path = self.state_root / "last-run.json"
        self.setup_state_path = self.state_root / "setup-state.json"
        self.operator_cues_path = self.state_root / "operator-cues.jsonl"

    def _analysis_import_time(
        self,
        project_id: str,
        requested: datetime | None,
    ) -> datetime:
        """Resolve RTC/STC provenance from immutable Project inventory metadata."""
        records = registered_project_records(self.sage_root)
        stored = (
            require_project_imported_at(self.sage_root, project_id)
            if project_id in records
            else None
        )
        if requested is not None:
            if requested.tzinfo is None or requested.utcoffset() is None:
                raise ValidationError(
                    "WIP import timestamp must include a timezone.",
                    code="INVALID_WIP_IMPORT_TIME",
                )
            requested_utc = requested.astimezone(timezone.utc).replace(microsecond=0)
            if stored is not None and requested_utc != stored:
                raise ValidationError(
                    f"Requested WIP import time does not match Project {project_id} inventory",
                    code="PROJECT_IMPORT_DATE_MISMATCH",
                    next_action=(
                        "Use the Project's recorded SAGE import date, or remove and re-add "
                        "the Project before creating a new snapshot-dated Job."
                    ),
                    details={
                        "project_id": project_id,
                        "recorded_imported_utc": stored.isoformat(),
                        "requested_imported_utc": requested_utc.isoformat(),
                    },
                )
            return stored or requested_utc
        if stored is not None:
            return stored
        return require_project_imported_at(self.sage_root, project_id)

    def tool_root(self, tool: str) -> Path:
        """Manage `tool root` for Job-scoped state and storage."""
        normalized = tool.strip().lower()
        if normalized not in PERSISTED_JOB_TOOLS:
            raise ValidationError(f"Unsupported tool: {tool}")
        return self.jobs_root / normalized

    def job_root(self, tool: str, job_id: str) -> Path:
        """Return the canonical directory for one Job."""
        job = validate_context_id(job_id, "job_id")
        assert job is not None
        return self.tool_root(tool) / job

    def discover(
        self,
        tool: str | None = None,
        *,
        include_archived: bool = False,
        include_unloadable: bool = False,
    ) -> list[Job]:
        """Load current Jobs in stable canonical-name order.

        A Job that fails its full load (a LEGACY or action-needed Job; `discover_report` explains why)
        is skipped, or, with `include_unloadable`, returned from its structure-valid manifest so it can
        still be listed, archived, deleted, or counted as a Project user.
        """
        tools: Iterable[str] = (tool.strip().lower(),) if tool else PERSISTED_JOB_TOOLS
        result: list[Job] = []
        for tool_id in tools:
            for manifest in sorted(self.tool_root(tool_id).glob("*/job.yml")):
                try:
                    job = self.load_job(manifest.parent.name, tool=tool_id)
                except SageError:
                    if not include_unloadable:
                        continue
                    try:
                        job = self._load_job_metadata(manifest.parent.name, tool=tool_id)
                    except SageError:
                        continue
                if include_archived or job.status != "ARCHIVED":
                    result.append(job)
        return sorted(result, key=lambda item: (item.tool, item.job_id.casefold()))

    def discover_report(
        self,
        tool: str | None = None,
        *,
        include_archived: bool = False,
    ) -> JobDiscoveryReport:
        """Collect valid Jobs and expected per-manifest issues without aborting discovery."""
        tools: Iterable[str] = (tool.strip().lower(),) if tool else PERSISTED_JOB_TOOLS
        jobs: list[Job] = []
        issues: list[JobLoadIssue] = []
        for tool_id in tools:
            for manifest in sorted(self.tool_root(tool_id).glob("*/job.yml")):
                try:
                    job = self.load_job(manifest.parent.name, tool=tool_id)
                except SageError as exc:
                    raw: dict[str, Any] = {}
                    try:
                        raw = load_yaml(manifest)
                    except SageError:
                        pass
                    status = str(raw.get("status") or "UNKNOWN").strip().upper()
                    if not include_archived and status == "ARCHIVED":
                        continue
                    issues.append(JobLoadIssue(
                        job_id=str(raw.get("job_id") or manifest.parent.name),
                        tool=str(raw.get("tool") or tool_id).strip().lower(),
                        display_name=str(raw.get("display_name") or raw.get("job_id") or manifest.parent.name),
                        status=status,
                        code=exc.code,
                        message=exc.message,
                        next_action=exc.next_action,
                        details=dict(exc.details),
                        manifest_path=manifest,
                    ))
                    continue
                if include_archived or job.status != "ARCHIVED":
                    jobs.append(job)
        return JobDiscoveryReport(
            jobs=tuple(sorted(jobs, key=lambda item: (item.tool, item.job_id.casefold()))),
            issues=tuple(sorted(issues, key=lambda item: (item.tool, item.job_id.casefold()))),
        )

    def load_job(self, job_id: str, *, tool: str | None = None) -> Job:
        """Load a Job and strictly qualify its current resource binding."""
        job = self._load_job_metadata(job_id, tool=tool)
        if job.tool == "nca":
            package = job.resources["numbers_package"]
            try:
                from .numbers.resources import resolve_reference_package

                bundle = resolve_reference_package(load_ecosystem(self.settings_path), str(package["package_id"]))
            except ValidationError as exc:
                if exc.code == "NCA_REFERENCE_NOT_IMPORTED":
                    # A Job pinned to a package that is no longer installed is LEGACY under the
                    # pre-release compatibility policy: kept, readable, deletable, but not runnable.
                    raise ConfigurationError(
                        f"Job {job.job_id} uses NCA reference package {package['package_id']}, which is not "
                        "installed in this SAGE. This Job is LEGACY: its reports stay readable, but it cannot run.",
                        code="NCA_JOB_LEGACY_PACKAGE",
                        next_action=(
                            f"Delete or archive Job {job.job_id}, then create a new NCA Job for "
                            f"{job.bindings.get('wip', 'the WIP')} to use the current package."
                        ),
                        details={**dict(exc.details), "package_id": str(package["package_id"])},
                    ) from exc
                raise ConfigurationError(
                    exc.message,
                    code=exc.code,
                    next_action=exc.next_action,
                    details=exc.details,
                ) from exc
            if package["sha256"] != bundle.sha256:
                raise ConfigurationError(
                    f"Job {job.job_id} numbers package bytes have changed",
                    code="NCA_REFERENCE_PACKAGE_STALE",
                )
        return job

    def _load_job_metadata(self, job_id: str, *, tool: str | None = None) -> Job:
        """Validate Job structure; governed NCA callers separately own sealed package trust."""
        job_id = validate_context_id(job_id, "job_id")
        assert job_id is not None
        tools = (tool.strip().lower(),) if tool else PERSISTED_JOB_TOOLS
        existing = [self.job_root(tool_id, job_id) / "job.yml" for tool_id in tools]
        existing = [path for path in existing if path.is_file()]
        if len(existing) != 1:
            if not existing:
                raise ConfigurationError(f"Job not found: {job_id}", code="JOB_STATE_INVALID")
            raise ConfigurationError(
                f"Job ID is ambiguous across workflow containers: {job_id}",
                code="JOB_STATE_INVALID",
            )
        path = existing[0]
        raw = load_yaml(path)
        required_fields = {
            "schema_version", "job_id", "tool", "display_name", "status",
            "bindings", "profiles", "defaults", "configuration_revision",
        }
        missing_fields = sorted(required_fields - set(raw))
        if missing_fields:
            raise ConfigurationError(
                f"Job {path.parent.name} is missing required fields: {', '.join(missing_fields)}",
                code="JOB_STATE_INVALID",
            )
        schema = require_string(raw.get("schema_version"), "job schema_version")
        if schema != JOB_SCHEMA_VERSION:
            raise ConfigurationError(
                f"Unsupported Job schema {schema!r}; expected {JOB_SCHEMA_VERSION!r}",
                code="JOB_STATE_INVALID",
            )
        manifest_job_id = require_string(raw.get("job_id"), "job job_id")
        job_tool = require_string(raw.get("tool"), "job tool").lower()
        if manifest_job_id != path.parent.name or not _JOB_ID_RE.fullmatch(manifest_job_id):
            raise ConfigurationError(f"Invalid or mismatched Job ID: {manifest_job_id}", code="JOB_STATE_INVALID")
        if job_tool not in PERSISTED_JOB_TOOLS or path.parent.parent.name != job_tool:
            raise ConfigurationError(f"Invalid or mismatched Job workflow: {job_tool}", code="JOB_STATE_INVALID")
        bindings = {
            str(key): require_string(value, f"job bindings.{key}")
            for key, value in require_mapping(raw.get("bindings"), "job bindings").items()
        }
        required, optional = _binding_contract(job_tool)
        allowed = required | optional
        missing = sorted(required - set(bindings))
        extra = sorted(set(bindings) - allowed)
        if missing:
            raise ConfigurationError(
                f"Job {manifest_job_id} is missing bindings: {', '.join(missing)}",
                code="JOB_STATE_INVALID",
            )
        if extra:
            raise ConfigurationError(
                f"Job {manifest_job_id} has unsupported bindings: {', '.join(extra)}",
                code="JOB_STATE_INVALID",
            )
        if job_tool == "bic":
            trio = [bindings["content_source"], bindings["lexical_donor"], bindings["generated_target"]]
            if len(set(trio)) != 3:
                raise ConfigurationError(
                    "BIC Job requires exactly_one SOURCE, DONOR, and TARGET; the three bindings must be distinct",
                    code="JOB_STATE_INVALID",
                )
        elif job_tool == "pcc":
            try:
                _validate_pcc_roles(manifest_job_id, bindings)
            except ValidationError as exc:
                raise ConfigurationError(exc.message, code=exc.code, details=exc.details) from exc
        elif job_tool in {"saw", "rtc"}:
            try:
                _validate_analysis_role_separation(manifest_job_id, bindings)
            except ValidationError as exc:
                raise ConfigurationError(
                    exc.message,
                    code=exc.code,
                    next_action=exc.next_action,
                    affected_scope=exc.affected_scope,
                    details=exc.details,
                ) from exc
        wip_snapshot: dict[str, Any] | None = None
        if job_tool in SNAPSHOT_WIP_WORKFLOWS:
            if "wip_snapshot" not in raw:
                raise ConfigurationError(
                    f"Job {manifest_job_id} is missing its WIP snapshot receipt", code="JOB_STATE_INVALID"
                )
            wip_snapshot = dict(
                require_mapping(raw.get("wip_snapshot"), "job wip_snapshot")
            )
            snapshot_project = require_string(
                wip_snapshot.get("project_id"), "job wip_snapshot.project_id"
            )
            snapshot_date = require_string(
                wip_snapshot.get("snapshot_date"), "job wip_snapshot.snapshot_date"
            )
            if snapshot_project != bindings["wip"]:
                raise ConfigurationError(
                    f"Job {manifest_job_id} WIP snapshot belongs to {snapshot_project}, "
                    f"not {bindings['wip']}", code="JOB_STATE_INVALID"
                )
            expected_job_id = (
                canonical_nca_job_id(bindings["wip"], snapshot_date)
                if job_tool == "nca"
                else canonical_analysis_job_id(
                    job_tool, bindings["wip"], snapshot_date, bindings.get("reference")
                )
            )
            if job_tool == "rtc" and manifest_job_id == f"RTC-{bindings['wip']}_{snapshot_date}":
                # Alpha RTC Job created before the REFERENCE joined the name: kept, not migrated.
                expected_job_id = manifest_job_id
            snapshot_receipt_path = path.parent / "snapshot" / "SNAPSHOT.json"
            if (
                not snapshot_receipt_path.is_file()
                and str(raw.get("status", "")).strip().upper() != "ARCHIVED"
            ):
                raise ConfigurationError(
                    f"Job {manifest_job_id} WIP snapshot evidence is missing", code="JOB_STATE_INVALID"
                )
            if snapshot_receipt_path.is_file():
                try:
                    snapshot_receipt = verify_wip_snapshot(
                        path.parent / "snapshot",
                        require_file_inventory=job_tool == "nca",
                    )
                except ValidationError as exc:
                    raise ConfigurationError(
                        exc.message,
                        code=exc.code,
                        details=exc.details,
                    ) from exc
                for field in ("project_id", "snapshot_date", "content_fingerprint"):
                    if snapshot_receipt.get(field) != wip_snapshot.get(field):
                        raise ConfigurationError(
                            f"Job {manifest_job_id} WIP snapshot receipt mismatch: {field}", code="JOB_STATE_INVALID"
                        )
        elif job_tool == "pcc":
            raw_defaults = raw.get("defaults")
            try:
                identity_bindings = dict(bindings)
                if isinstance(raw.get("wip_attached"), Mapping):
                    # A WIP attached after creation (plan D16) keeps the target-language identity.
                    identity_bindings.pop("wip", None)
                expected_job_id = _pcc_job_identity(
                    identity_bindings, raw_defaults if isinstance(raw_defaults, Mapping) else {}
                )
            except ValidationError as exc:
                raise ConfigurationError(
                    f"Job {manifest_job_id} has an invalid PCC identity: {exc.message}", code=exc.code
                ) from exc
        else:
            expected_job_id = default_job_name(
                job_tool,
                bindings["generated_target"] if job_tool == "bic" else bindings["wip"],
                bindings["content_source"] if job_tool == "bic" else bindings["reference"],
                bindings.get("lexical_donor"),
            )
        if manifest_job_id != expected_job_id:
            raise ConfigurationError(
                f"Job {manifest_job_id} canonical identity does not match bindings; expected {expected_job_id}",
                code="JOB_STATE_INVALID",
            )
        profiles = {
            str(key): require_string(value, f"job profiles.{key}")
            for key, value in require_mapping(raw.get("profiles"), "job profiles").items()
        }
        resources_raw = require_mapping(raw.get("resources", {}), "job resources")
        resources = {
            str(key): dict(require_mapping(value, f"job resources.{key}"))
            for key, value in resources_raw.items()
        }
        if job_tool == "nca":
            if set(resources) != {"numbers_package"}:
                raise ConfigurationError(
                    f"Job {manifest_job_id} requires exactly one numbers_package resource",
                    code="NCA_PACKAGE_BINDING_INVALID",
                )
            package = resources["numbers_package"]
            if set(package) != {"package_id", "sha256"}:
                raise ConfigurationError(
                    f"Job {manifest_job_id} has an invalid numbers_package resource",
                    code="NCA_PACKAGE_BINDING_INVALID",
                )
        elif resources:
            raise ConfigurationError(f"Job {manifest_job_id} has unsupported resources", code="JOB_STATE_INVALID")
        defaults = dict(require_mapping(raw.get("defaults"), "job defaults"))
        if job_tool == "nca":
            try:
                defaults = _validate_nca_defaults(defaults)
            except ValidationError as exc:
                raise ConfigurationError(exc.message, code=exc.code) from exc
        elif job_tool == "pcc":
            try:
                defaults = _validate_pcc_defaults(defaults)
            except ValidationError as exc:
                raise ConfigurationError(exc.message, code=exc.code, details=exc.details) from exc
        try:
            progress_quantifier = validate_job_progress_policy(
                require_mapping(raw.get("progress_quantifier", {}), "job progress_quantifier")
            ).to_dict()
        except ValueError as exc:
            raise ConfigurationError(
                f"Job {manifest_job_id} has invalid progress quantifier: {exc}",
                code="JOB_STATE_INVALID",
            ) from exc
        reporting = require_mapping(raw.get("reporting", {}), "job reporting")
        unsupported_reporting = sorted(set(reporting) - {"primary_language", "secondary_language"})
        if unsupported_reporting:
            raise ConfigurationError(
                f"Job {manifest_job_id} has unsupported reporting fields: "
                + ", ".join(unsupported_reporting), code="JOB_STATE_INVALID"
            )
        reporting_contract_persisted = "primary_language" in reporting
        primary_value = reporting.get("primary_language")
        if primary_value in (None, ""):
            # Compatibility for pre-language-governance Jobs.  Runtime refresh persists
            # this resolved value into reporting.primary_language before task creation.
            primary_value = defaults.get("report_language")
        if primary_value in (None, ""):
            primary_value = load_ecosystem(self.settings_path).human_output.operator_language
        elif str(primary_value).strip().upper() == "OPERATOR_LANGUAGE":
            primary_value = load_ecosystem(self.settings_path).human_output.operator_language
        primary_report_language = canonical_language_tag(
            str(primary_value),
            "job reporting primary_language",
        )
        secondary_value = reporting.get("secondary_language")
        secondary_report_language = (
            None
            if secondary_value in (None, "")
            else canonical_language_tag(
                str(secondary_value),
                "job reporting secondary_language",
            )
        )
        if secondary_report_language == primary_report_language:
            raise ConfigurationError(
                f"Job {manifest_job_id} secondary reporting language must differ from its primary language",
                code="JOB_STATE_INVALID",
            )
        status = require_string(raw.get("status"), "job status").upper()
        if status not in {"ACTIVE", "INACTIVE", "ARCHIVED"}:
            raise ConfigurationError(f"Unsupported Job status: {status}", code="JOB_STATE_INVALID")
        revision = raw.get("configuration_revision", 1)
        if not isinstance(revision, int) or revision < 1:
            raise ConfigurationError("Job configuration_revision must be a positive integer", code="JOB_STATE_INVALID")
        try:
            canonical_profiles = self._validate_project_bindings(
                tool=job_tool, job_id=manifest_job_id, bindings=bindings, profiles=profiles,
                validate_live_profiles=False,
            )
        except ValidationError as exc:
            raise ConfigurationError(
                f"Job {manifest_job_id} has invalid semantic bindings: {exc}",
                code=exc.code,
                next_action=exc.next_action,
                affected_scope=exc.affected_scope,
                details=exc.details,
            ) from exc
        return Job(
            job_id=manifest_job_id, tool=job_tool,
            display_name=require_string(raw.get("display_name", manifest_job_id), "job display_name"),
            status=status, bindings=bindings, profiles=canonical_profiles, resources=resources, defaults=defaults,
            progress_quantifier=progress_quantifier,
            primary_report_language=primary_report_language,
            secondary_report_language=secondary_report_language,
            reporting_contract_persisted=reporting_contract_persisted,
            configuration_revision=revision, wip_snapshot=wip_snapshot,
            root=path.parent, manifest_path=path,
            controller_root=self.controller_jobs_root / job_tool / manifest_job_id,
        )


    def _validate_project_bindings(
        self,
        *,
        tool: str,
        job_id: str,
        bindings: dict[str, str],
        profiles: dict[str, str] | None,
        validate_live_profiles: bool = True,
    ) -> dict[str, str]:
        """Resolve Job bindings and derive role-specific grammar profiles at Job scope."""
        # Project inventory stays role-neutral here; all semantic authority below is Job-scoped.
        config = load_ecosystem(self.settings_path)

        if tool == "bic":
            ordinary_roles = (
                ("content_source", "SOURCE"),
                ("lexical_donor", "DONOR"),
                ("generated_target", "TARGET"),
            )
        elif tool == "pcc":
            ordinary_roles = tuple(
                (key, role)
                for key, role in (("source", "SOURCE"), ("secondary_source", "SECONDARY SOURCE"), ("wip", "WIP"))
                if key in bindings
            )
        elif tool in {"saw", "rtc"}:
            ordinary_roles = (("wip", "WIP"), ("reference", "REFERENCE"))
        else:
            ordinary_roles = (("wip", "WIP"),)
        missing_project_bindings = [
            {"binding": key, "role": role, "project_id": bindings[key]}
            for key, role in ordinary_roles
            if bindings[key] not in config.projects
        ]
        if missing_project_bindings:
            rendered = ", ".join(
                f"{item['role']}={item['project_id']}" for item in missing_project_bindings
            )
            project_ids = ", ".join(item["project_id"] for item in missing_project_bindings)
            raise ValidationError(
                f"Job {job_id} references Projects that are not onboarded in SAGE: {rendered}",
                code="PROJECT_BINDING_MISMATCH",
                next_action=(
                    "Open Manage SAGE Scripture Projects > Add Projects to SAGE, add "
                    f"{project_ids}, then open the Job again."
                ),
                details={"missing_project_bindings": missing_project_bindings},
            )

        def bound(key: str, role: str):
            """Resolve one SAGE Project; ``role`` exists only in this Job binding."""
            resource_id = bindings[key]
            try:
                return config.project(resource_id)
            except ConfigurationError as exc:
                raise ValidationError(
                    f"Job {job_id} binding {key} references a Project that is not in SAGE: {resource_id}",
                    code="PROJECT_BINDING_MISMATCH",
                ) from exc

        def profile_candidates(project: Any, role: str) -> tuple[str, ...]:
            """Return role-compatible grammar profile references without mutating Project metadata."""
            namespace = config.language_profiles.get(project.language_code)
            if namespace is None:
                return ()
            values = tuple(
                f"{project.language_code}/{variant_id}"
                for variant_id in compatible_variant_ids(namespace.variants, role)
            )
            if project.profile_variant:
                preferred = f"{project.language_code}/{project.profile_variant}"
                if preferred in values:
                    return (preferred,) + tuple(value for value in values if value != preferred)
            return values

        def resolve_profile(project: Any, role: str, key: str) -> str:
            """Resolve one required Job grammar binding or return an actionable configuration error."""
            candidates = profile_candidates(project, role)
            requested = supplied.get(key)
            if requested is not None:
                if requested not in candidates:
                    raise ValidationError(
                        f"Job {job_id} profile {key}={requested} is not compatible with "
                        f"{project.project_id} as {role}",
                        code="LANGUAGE_PROFILE_ROLE_NOT_CONFIGURED",
                        details={"project": project.project_id, "role": role, "candidates": list(candidates)},
                    )
                return requested
            if len(candidates) == 1:
                return candidates[0]
            if not candidates:
                raise ValidationError(
                    f"Grammar Profile required for {project.language_code}. No compatible SAGE grammar "
                    f"profile is configured for {project.project_id} as {role}.",
                    code="LANGUAGE_PROFILE_NOT_CONFIGURED",
                    next_action=(
                        f"Open Maintain grammar profiles for {project.language_code}/{role}; choose a compatible "
                        "profile from the existing list or add a validated grammar-profile YAML file, then retry. "
                        "The Project remains available in SAGE."
                    ),
                    details={
                        "project": project.project_id,
                        "language": project.language_code,
                        "role": role,
                    },
                )
            raise ValidationError(
                f"More than one grammar profile is available for {project.project_id} as {role}",
                code="LANGUAGE_PROFILE_SELECTION_REQUIRED",
                next_action="Select the grammar profile to use for this Job binding.",
                details={"project": project.project_id, "role": role, "candidates": list(candidates)},
            )

        def optional_bound(key: str, role: str):
            """Resolve one optional original-language binding when configured."""
            if key not in bindings:
                return None
            return bound(key, role)

        supplied = dict(profiles or {})
        if tool == "bic":
            source = bound("content_source", "CONTENT_SOURCE")
            donor = bound("lexical_donor", "LEXICAL_DONOR")
            target = bound("generated_target", "GENERATED_TARGET")
            greek = optional_bound("original_language_greek", "ORIGINAL_LANGUAGE_GREEK")
            hebrew = optional_bound("original_language_hebrew", "ORIGINAL_LANGUAGE_HEBREW")
            for resource in (greek, hebrew):
                if resource is not None and resource.content_state != "LOCKED":
                    raise ValidationError(
                        f"BIC original-language resource {resource.project_id} must be LOCKED",
                        code="PROJECT_BINDING_MISMATCH",
                    )
            generated = generated_target_record(self.sage_root, target.project_id)
            if generated is not None and generated.get("owning_job") != job_id:
                raise ValidationError(
                    f"BIC localdata TARGET {target.project_id} belongs to Job {generated.get('owning_job')}",
                    code="BIC_GENERATED_TARGET_OWNED",
                    details={"project_id": target.project_id, "owning_job": generated.get("owning_job")},
                )
            if donor.language_code != target.language_code:
                raise ValidationError(
                    f"BIC DONOR language {donor.language_code} must match TARGET language {target.language_code}",
                    code="PROJECT_BINDING_MISMATCH",
                )
            expected_profiles = {
                "source_grammar": resolve_profile(source, "CONTENT_SOURCE", "source_grammar"),
                "donor_grammar": resolve_profile(donor, "LEXICAL_DONOR", "donor_grammar"),
                # DONOR language data is the TARGET's language evidence in every destination mode;
                # the TARGET Project is only the write destination (US/UK identity comes from DONOR).
                "target_grammar": resolve_profile(donor, "GENERATED_TARGET", "target_grammar"),
            }
        elif tool in {"saw", "rtc"}:
            wip = bound("wip", "WIP")
            reference = bound("reference", "REFERENCE")
            greek = optional_bound("original_language_greek", "ORIGINAL_LANGUAGE_GREEK")
            hebrew = optional_bound("original_language_hebrew", "ORIGINAL_LANGUAGE_HEBREW")
            for resource in (reference, greek, hebrew):
                if resource is not None and resource.content_state != "LOCKED":
                    raise ValidationError(
                        f"{tool.upper()} authority resource {resource.project_id} must be LOCKED",
                        code="PROJECT_BINDING_MISMATCH",
                    )
            expected_profiles = {
                "target_grammar": resolve_profile(wip, "WIP", "target_grammar"),
                "reference_grammar": resolve_profile(reference, "REFERENCE", "reference_grammar"),
            }
        elif tool == "pcc":
            if supplied:
                raise ValidationError(
                    f"Job {job_id} has unsupported profile bindings: PCC needs no grammar profile",
                    code="PROJECT_BINDING_MISMATCH",
                )
            for key, role in (("source", "REFERENCE"), ("secondary_source", "AUXILIARY_SCRIPTURE")):
                resource = optional_bound(key, role)
                if resource is not None and resource.content_state != "LOCKED":
                    raise ValidationError(
                        f"PCC SOURCE resource {resource.project_id} must be LOCKED",
                        code="PROJECT_BINDING_MISMATCH",
                    )
            optional_bound("wip", "WIP")
            # Language traits are measured from the texts (plan §7), so no grammar profile is bound.
            expected_profiles = {}
        elif tool == "nca":
            wip = bound("wip", "WIP")
            # Inventory state is role-neutral; runtime settings assign UNDER_REVIEW
            # from this Job's WIP binding without modifying the registered Project.
            selector = supplied.get("number_style")
            if set(supplied) - {"number_style"}:
                raise ValidationError(
                    f"Job {job_id} has unsupported profile bindings",
                    code="PROJECT_BINDING_MISMATCH",
                )
            if validate_live_profiles:
                namespace = config.language_profile(wip.language_profile)
                from .numbers.style import resolve_style_profile

                style = resolve_style_profile(
                    config,
                    selector,
                    language=wip.language_code,
                    script=namespace.script,
                    project=wip.project_id,
                )
                expected_profiles = {"number_style": style.selector} if style else {}
            elif selector is None and not supplied:
                expected_profiles = {}
            elif not isinstance(selector, str) or not selector.strip():
                raise ValidationError(
                    f"Job {job_id} has no Number Style Profile selector",
                    code="NCA_STYLE_PROFILE_NOT_CONFIGURED",
                )
            else:
                expected_profiles = {"number_style": selector.strip()}
        else:
            wip = bound("wip", "WIP")
            expected_profiles = {
                "target_grammar": resolve_profile(wip, "WIP", "target_grammar"),
            }
        unknown_profiles = sorted(set(supplied) - set(expected_profiles))
        if unknown_profiles:
            raise ValidationError(
                f"Job {job_id} has unsupported profile bindings: {', '.join(unknown_profiles)}",
                code="PROJECT_BINDING_MISMATCH",
            )
        for key, expected in expected_profiles.items():
            supplied[key] = expected
        return supplied

    def create_job(
        self,
        *,
        tool: str,
        job_id: str,
        display_name: str,
        bindings: dict[str, str],
        profiles: dict[str, str] | None = None,
        resources: dict[str, Any] | None = None,
        defaults: dict[str, Any] | None = None,
        primary_report_language: str | None = None,
        secondary_report_language: str | None = None,
        imported_at: datetime | None = None,
        overwrite: bool = False,
    ) -> Job:
        """Create one canonical Job from fixed SAGE Project bindings."""
        # Keep validation, runtime isolation, and receipt creation in this one transaction.
        normalized_tool = tool.strip().lower()
        if normalized_tool not in PERSISTED_JOB_TOOLS:
            raise ValidationError(f"Unsupported tool: {tool}")
        required_bindings, optional_bindings = _binding_contract(normalized_tool)
        allowed_bindings = required_bindings | optional_bindings
        binding_keys = set(bindings)
        missing_bindings = sorted(required_bindings - binding_keys)
        extra_bindings = sorted(binding_keys - allowed_bindings)
        if missing_bindings:
            raise ValidationError(
                f"Job is missing required bindings: {', '.join(missing_bindings)}",
                code="PROJECT_BINDING_MISMATCH",
            )
        if extra_bindings:
            raise ValidationError(
                f"Job has unsupported bindings: {', '.join(extra_bindings)}",
                code="PROJECT_BINDING_MISMATCH",
            )
        requested_id = job_id.strip()
        snapshot_time: datetime | None = None
        if normalized_tool in SNAPSHOT_WIP_WORKFLOWS:
            snapshot_time = self._analysis_import_time(bindings["wip"], imported_at)
            snapshot_date = snapshot_time.astimezone(timezone.utc).strftime("%Y%m%d")
            expected_id = (
                canonical_nca_job_id(bindings["wip"], snapshot_date)
                if normalized_tool == "nca"
                else canonical_analysis_job_id(
                    normalized_tool, bindings["wip"], snapshot_date, bindings.get("reference")
                )
            )
        elif normalized_tool == "pcc":
            defaults = _validate_pcc_defaults(dict(defaults or {}))
            expected_id = _pcc_job_identity(bindings, defaults)
        else:
            expected_id = default_job_name(
                normalized_tool,
                bindings["generated_target"] if normalized_tool == "bic" else bindings["wip"],
                bindings["content_source"] if normalized_tool == "bic" else bindings["reference"],
                bindings.get("lexical_donor"),
            )
        normalized_id = requested_id or expected_id
        if normalized_id != expected_id:
            raise ValidationError(
                f"Job name must be canonical binding-derived name {expected_id}: {job_id}",
                code="JOB_ID_MISMATCH",
            )
        if not _JOB_ID_RE.fullmatch(normalized_id):
            raise ValidationError(f"Invalid canonical Job name: {normalized_id}", code="JOB_ID_INVALID")
        if normalized_tool == "bic":
            trio = [bindings["content_source"], bindings["lexical_donor"], bindings["generated_target"]]
            if len(set(trio)) != 3:
                raise ValidationError(
                    "BIC Job requires one bound SOURCE resource, one bound DONOR resource, and one bound TARGET resource; the three bindings must be distinct",
                    code="PROJECT_BINDING_MISMATCH",
                )
        elif normalized_tool in {"saw", "rtc"}:
            _validate_analysis_role_separation(normalized_id, bindings)
        elif normalized_tool == "pcc":
            _validate_pcc_roles(normalized_id, bindings)
        canonical_resources = {str(key): dict(value) for key, value in (resources or {}).items()}
        if normalized_tool == "nca":
            if set(canonical_resources) != {"numbers_package"}:
                raise ValidationError(
                    "NCA Job requires exactly one immutable numbers_package resource",
                    code="NCA_PACKAGE_BINDING_INVALID",
                )
            package = canonical_resources["numbers_package"]
            if set(package) != {"package_id", "sha256"}:
                raise ValidationError(
                    "NCA numbers_package requires package_id and sha256",
                    code="NCA_PACKAGE_BINDING_INVALID",
                )
            from .numbers.resources import resolve_reference_package

            bundle = resolve_reference_package(load_ecosystem(self.settings_path), str(package["package_id"]))
            if package["sha256"] != bundle.sha256:
                raise ValidationError(
                    "NCA numbers_package hash differs from qualified package bytes",
                    code="NCA_REFERENCE_PACKAGE_STALE",
                )
        elif canonical_resources:
            raise ValidationError("Only NCA Jobs accept operator resource bindings")
        canonical_profiles = self._validate_project_bindings(
            tool=normalized_tool,
            job_id=normalized_id,
            bindings=bindings,
            profiles=profiles,
        )
        canonical_defaults = (
            _validate_nca_defaults(dict(defaults or {}))
            if normalized_tool == "nca"
            else _validate_pcc_defaults(dict(defaults or {}))
            if normalized_tool == "pcc"
            else dict(defaults or {})
        )
        if normalized_tool == "pcc" and bindings.get("wip"):
            self._require_pcc_target_language(bindings["wip"], canonical_defaults["target_language"])
        system_default = load_ecosystem(self.settings_path).human_output.operator_language
        legacy_default = dict(defaults or {}).get("report_language")
        requested_primary = primary_report_language or legacy_default or system_default
        if str(requested_primary).strip().upper() == "OPERATOR_LANGUAGE":
            requested_primary = system_default
        canonical_primary = canonical_language_tag(
            str(requested_primary),
            "job reporting primary_language",
        )
        canonical_secondary = (
            canonical_language_tag(
                secondary_report_language,
                "job reporting secondary_language",
            )
            if secondary_report_language
            else None
        )
        if canonical_secondary == canonical_primary:
            raise ValidationError(
                "Job secondary reporting language must differ from its primary reporting language",
                code="JOB_REPORTING_LANGUAGE_CONFLICT",
            )
        root = self.job_root(normalized_tool, normalized_id)
        if root.exists() and not overwrite:
            existing = self.load_job(normalized_id, tool=normalized_tool)
            if existing.bindings != bindings:
                raise ValidationError(
                    f"Job {normalized_id} already exists with different resource bindings",
                    code="PROJECT_BINDING_MISMATCH",
                    details={"existing": existing.bindings, "requested": bindings},
                )
            return existing
        controller_root = self.controller_jobs_root / normalized_tool / normalized_id
        created_root = not root.exists()
        created_controller = not controller_root.exists()
        try:
            root.mkdir(parents=True, exist_ok=True)
            for relative in ("runs", "diagnostics", "exports"):
                (root / relative).mkdir(parents=True, exist_ok=True)
            for relative in ("state", "locks", "transactions", "indexes", "cache"):
                (controller_root / relative).mkdir(parents=True, exist_ok=True)
            if normalized_tool == "bic":
                for relative in ("memory", "generations", "target-history"):
                    (root / relative).mkdir(parents=True, exist_ok=True)
            wip_snapshot = None
            if normalized_tool in SNAPSHOT_WIP_WORKFLOWS:
                assert snapshot_time is not None
                wip_snapshot = capture_wip_snapshot(
                    self.sage_root,
                    settings_path=self.settings_path,
                    project_id=bindings["wip"],
                    destination=root / "snapshot",
                    imported_at=snapshot_time,
                )
            payload = {
                "schema_version": JOB_SCHEMA_VERSION,
                "job_id": normalized_id,
                "tool": normalized_tool,
                "display_name": display_name.strip() or normalized_id,
                "status": "ACTIVE",
                "bindings": bindings,
                "profiles": canonical_profiles,
                "resources": canonical_resources,
                "defaults": canonical_defaults,
                "progress_quantifier": (
                    {
                        "basis": "EXPECTED_NUMERIC_UNITS",
                        "advancement": "FINALIZED_TASKS_ONLY",
                        "visual_cells": 10,
                    }
                    if normalized_tool == "nca"
                    else DEFAULT_JOB_PROGRESS_POLICY.to_dict()
                ),
                "reporting": {
                    "primary_language": canonical_primary,
                    "secondary_language": canonical_secondary,
                },
                "configuration_revision": 1,
            }
            if wip_snapshot is not None:
                payload["wip_snapshot"] = wip_snapshot
            atomic_write_text(root / "job.yml", _safe_yaml(payload))
            atomic_write_text(root / "README.md", self._render_project_readme(payload))
            project = self.load_job(normalized_id, tool=normalized_tool)
            self.write_runtime_files(project)
            return project
        except Exception:
            if created_root and root.exists():
                shutil.rmtree(root)
            if created_controller and controller_root.exists():
                shutil.rmtree(controller_root)
            raise

    def _require_pcc_target_language(self, wip_id: str, target_language: str) -> None:
        """Reject a PCC WIP whose language differs from the Job's target language."""
        wip = load_ecosystem(self.settings_path).project(wip_id)
        if canonical_language_tag(wip.language_code, "PCC WIP language") != target_language:
            raise ValidationError(
                f"PCC WIP {wip_id} is in {wip.language_code}, not the Job target language {target_language}",
                code="PCC_TARGET_LANGUAGE_MISMATCH",
                next_action="Use the WIP's own language as the PCC target language.",
                details={"wip": wip_id, "wip_language": wip.language_code, "target_language": target_language},
            )

    def revise_job(
        self,
        project: Job,
        *,
        display_name: str | None = None,
        bindings: dict[str, str] | None = None,
        profiles: dict[str, str] | None = None,
        defaults: dict[str, Any] | None = None,
        reporting: dict[str, Any] | None = None,
        status: str | None = None,
    ) -> Job:
        """Apply a bounded manifest revision and rebuild derived runtime files."""
        raw = load_yaml(project.manifest_path)
        if display_name is not None:
            normalized_name = display_name.strip()
            if not normalized_name:
                raise ValidationError("Job display name cannot be blank")
            raw["display_name"] = normalized_name
        if bindings is not None:
            if project.tool in SNAPSHOT_WIP_WORKFLOWS:
                raise ValidationError(
                    f"{project.tool.upper()} Project bindings are immutable for the Job lifetime",
                    code="JOB_BINDINGS_IMMUTABLE",
                    next_action=(
                        "Create a new Job to use a different WIP or REFERENCE Project. "
                        "Refresh the WIP snapshot only when the bound WIP Project itself was reimported."
                    ),
                    details={
                        "job_id": project.job_id,
                        "current_bindings": dict(project.bindings),
                        "requested_bindings": dict(bindings),
                    },
                )
            else:
                raise ValidationError(
                    "Job Project bindings cannot be revised through this operation",
                    code="JOB_BINDING_REVISION_UNSUPPORTED",
                )
        if profiles is not None:
            if project.tool != "nca":
                raise ValidationError(
                    "Profile revision is supported only for NCA number-style selection",
                    code="JOB_PROFILE_REVISION_UNSUPPORTED",
                )
            nonclosed = [
                run.run_id
                for run in self.list_runs(project)
                if run.status not in RUN_CLOSED_STATUSES
            ]
            if nonclosed:
                raise ValidationError(
                    "Cannot revise the NCA number-style profile while a Run is open",
                    code="NCA_STYLE_PROFILE_RUN_OPEN",
                    details={"run_ids": nonclosed},
                )
            canonical = self._validate_project_bindings(
                tool=project.tool,
                job_id=project.job_id,
                bindings=dict(project.bindings),
                profiles=dict(profiles),
            )
            raw["profiles"] = canonical
        if defaults is not None:
            if project.tool != "nca":
                # Every revision changes the sealed runtime settings, which would stale an open Run's tasks.
                nonclosed = self.open_run_ids(project)
                if nonclosed:
                    raise ValidationError(
                        "Cannot change Job defaults while a Run is open",
                        code="JOB_DEFAULTS_RUN_OPEN",
                        next_action="Finish or abandon the open Run, then change the defaults; they apply to later Runs.",
                        details={"run_ids": nonclosed},
                    )
            raw["defaults"] = (
                _validate_nca_defaults(defaults)
                if project.tool == "nca"
                else _validate_pcc_defaults(defaults)
                if project.tool == "pcc"
                else dict(defaults)
            )
            if project.tool == "pcc" and raw["defaults"]["target_language"] != project.defaults["target_language"]:
                raise ValidationError(
                    "The PCC target language is part of the Job identity and cannot change",
                    code="PCC_TARGET_LANGUAGE_IMMUTABLE",
                    next_action="Create a new PCC Job for a different target language.",
                )
        if reporting is not None:
            unsupported_reporting = sorted(set(reporting) - {"primary_language", "secondary_language"})
            if unsupported_reporting:
                raise ValidationError(
                    "Job reporting accepts only primary_language and secondary_language",
                    code="JOB_REPORTING_FIELD_INVALID",
                    details={"unsupported": unsupported_reporting},
                )
            primary = reporting.get("primary_language", project.primary_report_language)
            canonical_primary = canonical_language_tag(
                str(primary),
                "job reporting primary_language",
            )
            secondary = reporting.get("secondary_language", project.secondary_report_language)
            canonical_secondary = (
                canonical_language_tag(
                    str(secondary),
                    "job reporting secondary_language",
                )
                if secondary not in (None, "")
                else None
            )
            if canonical_secondary == canonical_primary:
                raise ValidationError(
                    "Job secondary reporting language must differ from its primary reporting language",
                    code="JOB_REPORTING_LANGUAGE_CONFLICT",
                )
            raw["reporting"] = {
                "primary_language": canonical_primary,
                "secondary_language": canonical_secondary,
            }
        if status is not None:
            normalized_status = status.strip().upper()
            if normalized_status not in {"ACTIVE", "INACTIVE", "ARCHIVED"}:
                raise ValidationError(f"Unsupported Job status: {status}")
            raw["status"] = normalized_status
        revision = raw.get("configuration_revision", project.configuration_revision)
        if not isinstance(revision, int) or revision < 1:
            raise ConfigurationError("Job configuration_revision must be a positive integer")
        raw["configuration_revision"] = revision + 1
        raw["revised_utc"] = _utc_now()
        atomic_write_text(project.manifest_path, _safe_yaml(raw))
        # A status-only change (archive, deactivate) needs no resource trust, so LEGACY Jobs can be archived.
        status_only = all(value is None for value in (display_name, bindings, profiles, defaults, reporting))
        load = self._load_job_metadata if status_only else self.load_job
        updated = load(project.job_id, tool=project.tool)
        atomic_write_text(updated.root / "README.md", self._render_project_readme(raw))
        # NCA check defaults and display metadata govern the next Run only. Avoid
        # rewriting an open Run's otherwise identical ACT settings fingerprint.
        nca_runtime_unchanged = (
            project.tool == "nca"
            and profiles is None
            and bindings is None
        )
        if not nca_runtime_unchanged:
            self.write_runtime_files(updated)
        return load(project.job_id, tool=project.tool)

    def refresh_job_snapshot(
        self,
        project: Job,
        *,
        imported_at: datetime | None = None,
    ) -> Job:
        """Refresh mutable WIP evidence without changing any sealed Run snapshot."""
        current = self.load_job(project.job_id, tool=project.tool)
        if current.tool not in SNAPSHOT_WIP_WORKFLOWS or current.wip_snapshot is None:
            raise ValidationError(
                "WIP snapshot refresh is available only for RTC, STC, and NCA Jobs",
                code="JOB_SNAPSHOT_REFRESH_UNSUPPORTED",
            )
        if current.status != "ACTIVE":
            raise ValidationError(
                f"Cannot refresh a {current.status.lower()} Job snapshot",
                code="JOB_SNAPSHOT_REFRESH_STATUS_INVALID",
            )
        nonclosed = [
            run.run_id
            for run in self.list_runs(current)
            if run.status not in RUN_CLOSED_STATUSES
        ]
        if nonclosed:
            raise ValidationError(
                f"Cannot refresh WIP snapshot while a non-closed Run exists: {', '.join(nonclosed)}",
                code="JOB_SNAPSHOT_REFRESH_RUN_OPEN",
                next_action="Complete or abandon the active Run, then refresh the WIP snapshot.",
                details={"run_ids": nonclosed},
            )

        refresh_time = self._analysis_import_time(
            current.bindings["wip"],
            imported_at,
        )
        snapshot_date = refresh_time.astimezone(timezone.utc).strftime("%Y%m%d")
        next_job_id = (
            canonical_nca_job_id(current.bindings["wip"], snapshot_date)
            if current.tool == "nca"
            else canonical_analysis_job_id(
                current.tool, current.bindings["wip"], snapshot_date, current.bindings.get("reference")
            )
        )
        lock_path = current.controller_root / "locks" / "snapshot-refresh.lock"
        with WorkspaceLock(lock_path, f"{current.tool.upper()}_SNAPSHOT_REFRESH"):
            # A changed import date changes Job identity; the prior Job is archived so
            # its sealed Runs keep pointing at the snapshot they actually analyzed.
            if next_job_id != current.job_id:
                if (self.job_root(current.tool, next_job_id) / "job.yml").exists():
                    raise ValidationError(
                        f"Snapshot-dated Job already exists: {next_job_id}",
                        code="JOB_SNAPSHOT_DATE_EXISTS",
                    )
                replacement = self.create_job(
                    tool=current.tool,
                    job_id=next_job_id,
                    display_name=current.display_name,
                    bindings=dict(current.bindings),
                    profiles=dict(current.profiles),
                    resources=dict(current.resources),
                    defaults=dict(current.defaults),
                    primary_report_language=current.primary_report_language,
                    secondary_report_language=current.secondary_report_language,
                    imported_at=refresh_time,
                )
                try:
                    replacement_raw = load_yaml(replacement.manifest_path)
                    replacement_raw["progress_quantifier"] = dict(current.progress_quantifier)
                    replacement_raw["configuration_revision"] = current.configuration_revision + 1
                    replacement_raw["refreshed_from_job"] = current.job_id
                    replacement_raw["revised_utc"] = _utc_now()
                    atomic_write_text(replacement.manifest_path, _safe_yaml(replacement_raw))
                    replacement = self.load_job(replacement.job_id, tool=replacement.tool)
                    atomic_write_text(
                        replacement.root / "README.md",
                        self._render_project_readme(replacement_raw),
                    )
                    self.write_runtime_files(replacement)
                except Exception:
                    if replacement.root.exists():
                        shutil.rmtree(replacement.root)
                    if replacement.controller_root.exists():
                        shutil.rmtree(replacement.controller_root)
                    raise

                old_raw = load_yaml(current.manifest_path)
                old_raw["status"] = "ARCHIVED"
                old_raw["configuration_revision"] = current.configuration_revision + 1
                old_raw["replaced_by_job"] = replacement.job_id
                old_raw["revised_utc"] = _utc_now()
                atomic_write_text(current.manifest_path, _safe_yaml(old_raw))
                if self.active_jobs().get(current.tool) == current.job_id:
                    self.set_active_job(current.tool, replacement.job_id)
                old_snapshot = current.root / "snapshot"
                if old_snapshot.exists():
                    shutil.rmtree(old_snapshot)
                return self.load_job(replacement.job_id, tool=replacement.tool)

            temporary_root = Path(
                tempfile.mkdtemp(prefix="snapshot-refresh-", dir=current.controller_root)
            )
            staged_snapshot = temporary_root / "snapshot"
            old_snapshot = current.root / "snapshot"
            backup_snapshot = temporary_root / "previous-snapshot"
            swapped = False
            previous_manifest = load_yaml(current.manifest_path)
            try:
                receipt = capture_wip_snapshot(
                    self.sage_root,
                    settings_path=self.settings_path,
                    project_id=current.bindings["wip"],
                    destination=staged_snapshot,
                    imported_at=refresh_time,
                )
                os.replace(old_snapshot, backup_snapshot)
                os.replace(staged_snapshot, old_snapshot)
                swapped = True
                raw = load_yaml(current.manifest_path)
                raw["wip_snapshot"] = receipt
                raw["configuration_revision"] = current.configuration_revision + 1
                raw["revised_utc"] = _utc_now()
                atomic_write_text(current.manifest_path, _safe_yaml(raw))
                updated = self.load_job(current.job_id, tool=current.tool)
                atomic_write_text(updated.root / "README.md", self._render_project_readme(raw))
                self.write_runtime_files(updated)
                return self.load_job(updated.job_id, tool=updated.tool)
            except Exception:
                if swapped:
                    if old_snapshot.exists():
                        shutil.rmtree(old_snapshot)
                    if backup_snapshot.exists():
                        os.replace(backup_snapshot, old_snapshot)
                    atomic_write_text(
                        current.manifest_path,
                        _safe_yaml(previous_manifest),
                    )
                raise
            finally:
                if temporary_root.exists():
                    shutil.rmtree(temporary_root)

    def remove_job(self, project: Job, *, remove_reports: bool = False) -> None:
        """Remove all Job-owned work and optionally its separately published reports."""
        # Deletion needs only a structure-valid manifest, so LEGACY Jobs can always be removed.
        current = self._load_job_metadata(project.job_id, tool=project.tool)
        if self.active_jobs().get(current.tool) == current.job_id:
            self.set_active_job(current.tool, None)
        if self.last_run_path.is_file():
            try:
                last = json.loads(self.last_run_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                last = {}
            if isinstance(last, dict) and last.get("job_id") == current.job_id and last.get("tool") == current.tool:
                self.last_run_path.unlink(missing_ok=True)
        shutil.rmtree(current.root)
        if current.controller_root.exists():
            shutil.rmtree(current.controller_root)
        inactive = self.controller_jobs_root / "inactive" / current.tool / current.job_id
        if inactive.exists():
            shutil.rmtree(inactive)
        if remove_reports:
            published_reports = self.storage.reports_root / current.job_id
            if published_reports.exists():
                shutil.rmtree(published_reports)
        if current.tool == "bic":
            # A SAGE-created localdata TARGET is released for reuse; its book files stay for the Operator.
            release_generated_target(self.sage_root, current.bindings.get("generated_target", ""), delete_folder=False)

    @staticmethod
    def _exportable_project_files(project: Job, destination: Path) -> list[Path]:
        """Return stable project-owned files while excluding regenerable runtime clutter."""
        excluded_roots = {
            project.root / ".sage" / "cache",  # legacy package residue; excluded if encountered
            project.root / ".sage" / "workspace_data",
            project.root / ".sage" / "locks",
        }
        files: list[Path] = []
        for path in sorted(project.root.rglob("*")):
            if not path.is_file() or path.resolve() == destination.resolve():
                continue
            if any(path.is_relative_to(root) for root in excluded_roots):
                continue
            if "__pycache__" in path.parts or path.suffix in {".pyc", ".pyo"}:
                continue
            files.append(path)
        return files

    def export_job(self, project: Job, destination: Path | None = None) -> Path:
        """Create one deterministic portable ZIP containing only this Job."""
        target = destination or project.root / "exports" / f"{project.job_id}-backup.zip"
        target = target.expanduser().resolve()
        target.parent.mkdir(parents=True, exist_ok=True)
        files = self._exportable_project_files(project, target)
        manifest = {
            "schema_version": "1.0",
            "export_type": "SAGE_JOB",
            "job_id": project.job_id,
            "tool": project.tool,
            "configuration_revision": project.configuration_revision,
            "file_count": len(files),
        }
        with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
            info = zipfile.ZipInfo("EXPORT-MANIFEST.json", date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            archive.writestr(info, json.dumps(manifest, indent=2, sort_keys=True) + "\n")
            for path in files:
                relative = path.relative_to(project.root).as_posix()
                info = zipfile.ZipInfo(relative, date_time=(1980, 1, 1, 0, 0, 0))
                info.compress_type = zipfile.ZIP_DEFLATED
                info.external_attr = 0o644 << 16
                archive.writestr(info, path.read_bytes())
        return target

    def export_run(
        self,
        project: Job,
        run: Run,
        destination: Path | None = None,
    ) -> Path:
        """Create a deterministic project-labeled bundle for one bounded run."""
        if run.job_id != project.job_id:
            raise ValidationError("Run does not belong to the selected project")
        target = destination or project.root / "exports" / f"{run.run_id}.zip"
        target = target.expanduser().resolve()
        target.parent.mkdir(parents=True, exist_ok=True)
        files = [path for path in sorted(run.root.rglob("*")) if path.is_file()]
        manifest = {
            "schema_version": "1.0",
            "export_type": "SAGE_RUN",
            "job_id": project.job_id,
            "tool": project.tool,
            "run_id": run.run_id,
            "status": run.status,
            "file_count": len(files),
        }
        with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
            info = zipfile.ZipInfo("EXPORT-MANIFEST.json", date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            archive.writestr(info, json.dumps(manifest, indent=2, sort_keys=True) + "\n")
            for path in files:
                relative = path.relative_to(run.root).as_posix()
                info = zipfile.ZipInfo(relative, date_time=(1980, 1, 1, 0, 0, 0))
                info.compress_type = zipfile.ZIP_DEFLATED
                info.external_attr = 0o644 << 16
                archive.writestr(info, path.read_bytes())
        return target

    def _render_project_readme(self, payload: dict[str, Any]) -> str:
        """Render one human-facing project summary using canonical binding terminology."""
        bindings = dict(payload["bindings"])
        profiles = dict(payload.get("profiles", {}))
        lines = [
            f"# {payload['display_name']}",
            "",
            f"- Tool: `{str(payload['tool']).upper()}`",
            f"- Job: `{payload.get('job_id')}`",
            f"- Status: `{payload['status']}`",
            f"- Primary report language: `{dict(payload.get('reporting') or {}).get('primary_language') or 'MISSING'}`",
            f"- Secondary report language: `{dict(payload.get('reporting') or {}).get('secondary_language') or 'NONE'}`",
            "",
            "The Job-owned primary language governs canonical report narrative. When an optional secondary report language is configured, its downstream rendering is assistive, has lower unverified translation confidence, and must be checked against the primary before action. It adds model usage and report compilation time and requires more human review than a single-language report. Canonical machine evidence remains authoritative.",
            "",
            "## Bound resources",
            "",
        ]
        if str(payload["tool"]).lower() == "bic":
            lines.extend([
                f"- SOURCE — one bound resource: `{bindings['content_source']}`",
                f"- DONOR — one bound resource: `{bindings['lexical_donor']}`",
                f"- TARGET — one bound resource: `{bindings['generated_target']}`",
                f"- Configured Greek resource: `{bindings.get('original_language_greek') or 'NOT_CONFIGURED'}`",
                f"- Configured Hebrew resource: `{bindings.get('original_language_hebrew') or 'NOT_CONFIGURED'}`",
                f"- Selected SOURCE grammar profile: `{profiles.get('source_grammar') or 'NOT_CONFIGURED'}`",
                f"- Selected TARGET grammar profile: `{profiles.get('target_grammar') or 'NOT_CONFIGURED'}`",
            ])
        elif str(payload["tool"]).lower() in {"saw", "rtc"}:
            lines.extend([
                f"- WIP — one bound resource: `{bindings['wip']}`",
                f"- REFERENCE — one bound resource: `{bindings['reference']}`",
                f"- Configured Greek resource: `{bindings.get('original_language_greek') or 'NOT_CONFIGURED'}`",
                f"- Configured Hebrew resource: `{bindings.get('original_language_hebrew') or 'NOT_CONFIGURED'}`",
                f"- Selected WIP grammar profile: `{profiles.get('target_grammar') or 'NOT_CONFIGURED'}`",
            ])
        elif str(payload["tool"]).lower() == "pcc":
            defaults = dict(payload.get("defaults", {}))
            lines.extend([
                f"- SOURCE (controls) — one bound resource: `{bindings['source']}`",
                f"- Secondary SOURCE (evidence only): `{bindings.get('secondary_source') or 'NOT_CONFIGURED'}`",
                f"- WIP: `{bindings.get('wip') or 'NOT_CONFIGURED (terms list only)'}`",
                f"- Target language: `{defaults.get('target_language') or 'NOT_CONFIGURED'}`",
                "- Decision journal: `glossary/review-journal.jsonl` (append-only)",
            ])
        elif str(payload["tool"]).lower() == "nca":
            package = dict(payload.get("resources", {})).get("numbers_package", {})
            lines.extend([
                f"- WIP Project: `{bindings['wip']}`",
                f"- Number package: `{package.get('package_id') or 'NOT_CONFIGURED'}`",
                f"- Selected Number Style Profile: `{profiles.get('number_style') or 'NOT_CONFIGURED'}`",
            ])
        else:
            lines.extend([
                f"- WIP Project: `{bindings['wip']}`",
                "- Original-language authority: exact `GRK` or `HEB` resource selected by Book canon.",
                f"- Selected WIP grammar profile: `{profiles.get('target_grammar') or 'NOT_CONFIGURED'}`",
            ])
        lines.extend(
            [
                "",
                "## Directory use",
                "",
                "- `runs/`: bounded operator Runs and immutable governed tasks.",
                "- `diagnostics/`: Job-local technical execution and validation diagnostics; finalized Operator reports are published only under root `reports/<job-id>/`.",
                "- `exports/`: portable Job and Run export archives.",
                "- Controller-owned runtime state is stored outside this folder under `localdata/.system/jobs/`.",
                "- BIC `memory/` and `generations/` belong only to that BIC Job; analysis Jobs have no generation-handoff state.",
                "",
            ]
        )
        return "\n".join(lines)

    def _base_raw(self) -> dict[str, Any]:
        """Load effective Core + local settings plus operator-owned resource registrations."""
        raw, _override_path, _resolutions = load_effective_settings(self.settings_path)
        raw = merge_registered_projects(raw, self.sage_root)
        raw = apply_original_language_resources(raw, self.sage_root)
        return apply_resource_mounts(raw, self.sage_root)

    def _base_profile(self, tool: str, raw: dict[str, Any]) -> dict[str, Any]:
        """Manage ` base profile` for Job-scoped state and storage."""
        workflow = require_mapping(require_mapping(raw.get("workflows"), "workflows").get(tool), f"workflows.{tool}")
        profile_value = require_string(workflow.get("profile"), f"workflows.{tool}.profile")
        profile_path = resolve_declared_path(self.sage_root, profile_value, f"workflows.{tool}.profile")
        return load_yaml(profile_path)

    def write_runtime_files(self, project: Job) -> Path:
        """Derive a stable Job-scoped ecosystem settings file and workflow profile."""
        raw = self._base_raw()
        project_profile = self._base_profile(project.runtime_tool, raw)
        if project.tool == "bic":
            role_bindings = {
                "CONTENT_SOURCE": project.bindings["content_source"],
                "LEXICAL_DONOR": project.bindings["lexical_donor"],
                "GENERATED_TARGET": project.bindings["generated_target"],
            }
        elif project.tool in {"saw", "rtc"}:
            role_bindings = {
                "WIP": project.bindings["wip"],
                "REFERENCE": project.bindings["reference"],
            }
        elif project.tool == "pcc":
            role_bindings = {"REFERENCE": project.bindings["source"]}
            if project.bindings.get("secondary_source"):
                role_bindings["AUXILIARY_SCRIPTURE"] = project.bindings["secondary_source"]
            if project.bindings.get("wip"):
                role_bindings["WIP"] = project.bindings["wip"]
        else:
            role_bindings = {"WIP": project.bindings["wip"]}
        if project.tool in ANALYSIS_WORKFLOWS:
            available_projects = require_mapping(raw.get("projects", {}), "projects")
            if "GRK" in available_projects:
                role_bindings["ORIGINAL_LANGUAGE_GREEK"] = "GRK"
            if "HEB" in available_projects:
                role_bindings["ORIGINAL_LANGUAGE_HEBREW"] = "HEB"
        else:
            if project.bindings.get("original_language_greek"):
                role_bindings["ORIGINAL_LANGUAGE_GREEK"] = project.bindings["original_language_greek"]
            if project.bindings.get("original_language_hebrew"):
                role_bindings["ORIGINAL_LANGUAGE_HEBREW"] = project.bindings["original_language_hebrew"]
        project_profile["bindings"] = role_bindings
        if project.tool == "bic":
            permissions = dict(require_mapping(project_profile.get("permissions", {}), "BIC permissions"))
            permissions["may_write_projects"] = [project.bindings["generated_target"]]
            project_profile["permissions"] = permissions
        else:
            permissions = dict(require_mapping(project_profile.get("permissions", {}), "analysis permissions"))
            permissions["may_write_projects"] = []
            project_profile["permissions"] = permissions
        atomic_write_text(project.runtime_profile_path, _safe_yaml(project_profile))

        ecosystem = dict(require_mapping(raw.get("ecosystem"), "ecosystem"))
        ecosystem["configured"] = True
        raw["ecosystem"] = ecosystem
        paths = dict(require_mapping(raw.get("paths"), "paths"))
        paths["sage_root"] = str(self.sage_root)
        controller_token = f"@system/jobs/{project.tool}/{project.job_id}"
        paths["cache_root"] = f"{controller_token}/cache"
        paths["runtime_state_root"] = controller_token
        raw["paths"] = paths

        if project.tool == "bic":
            # A SAGE-created localdata TARGET folder may have been removed by a data reset.
            ensure_generated_target_folder(self.sage_root, project.bindings["generated_target"])
        registered = require_mapping(raw.get("projects", {}), "projects")
        bound_ids = set(role_bindings.values())
        # Each workflow is isolated; enable only this Job's bound resources.
        required_resource_ids = bound_ids
        projects_root = self.storage.projects_root
        custom_default = str(
            require_mapping(raw.get("versification", {}), "versification").get(
                "custom_file_default", "custom.vrs"
            )
        )
        effective_roles: dict[str, list[str]] = {}
        for role, resource_id in role_bindings.items():
            effective_roles.setdefault(resource_id, []).append(role)
        grammar_variants: dict[str, str] = {}
        if project.tool == "bic":
            grammar_variants[project.bindings["content_source"]] = project.profiles["source_grammar"].split("/", 1)[-1]
            grammar_variants[project.bindings["generated_target"]] = project.profiles["target_grammar"].split("/", 1)[-1]
        elif project.tool not in {"nca", "pcc"}:
            grammar_variants[project.bindings["wip"]] = project.profiles["target_grammar"].split("/", 1)[-1]
        for resource_id, value in registered.items():
            item = dict(require_mapping(value, f"projects.{resource_id}"))
            resource_path = Path(str(item.get("path", resource_id)))
            external_value = item.get("external_path")
            resource_root = (
                Path(str(external_value)).expanduser().resolve()
                if external_value not in (None, "")
                else (projects_root / resource_path).resolve()
            )
            present = resource_root.is_dir()
            item["enabled"] = bool(resource_id in required_resource_ids and present)
            scope = dict(require_mapping(item.get("scope", {}), f"projects.{resource_id}.scope"))
            roles = sorted(effective_roles.get(resource_id, []))
            scope["roles"] = roles
            item["scope"] = scope
            language = dict(require_mapping(item.get("language", {}), f"projects.{resource_id}.language"))
            if resource_id in grammar_variants:
                language["variant"] = grammar_variants[resource_id]
            else:
                language.pop("variant", None)
            item["language"] = language
            # Project inventory is role-neutral. Runtime state/content/writer semantics are
            # derived solely from the active Job binding.
            if "GENERATED_TARGET" in roles:
                item["kind"] = "GENERATED_SCRIPTURE"
                item["content_state"] = "UNDER_REVIEW"
                item["producer"] = "bic"
                item["consumers"] = []
                item["coverage_policy"] = "PRESENT_CHAPTERS_ONLY"
            elif "WIP" in roles:
                item["kind"] = "SCRIPTURE"
                item["content_state"] = "UNDER_REVIEW"
                item.pop("producer", None)
                item["consumers"] = [project.tool]
            else:
                item["kind"] = "SCRIPTURE"
                item["content_state"] = "LOCKED"
                item.pop("producer", None)
            if external_value not in (None, ""):
                target_id = project.bindings.get("generated_target") if project.tool == "bic" else None
                if resource_id == target_id:
                    item["external_access_mode"] = READ_WRITE_TARGET
                else:
                    item["external_access_mode"] = READ_ONLY_SCRIPTURE
            versification = dict(
                require_mapping(item.get("versification", {}), f"projects.{resource_id}.versification")
            )
            if str(versification.get("custom_file", "")).strip().lower() == "auto":
                candidate = resource_root / custom_default
                versification["custom_file"] = custom_default if candidate.is_file() else "none"
                item["versification"] = versification
            registered[resource_id] = item
        raw["projects"] = registered

        workflow_data = require_mapping(raw.get("workflows"), "workflows")
        for workflow_id in TOOL_IDS:
            if workflow_id not in workflow_data:
                continue
            entry = dict(require_mapping(workflow_data.get(workflow_id), f"workflows.{workflow_id}"))
            if workflow_id == project.runtime_tool:
                controller_token = f"@system/jobs/{project.tool}/{project.job_id}"
                job_token = f"@jobs/{project.tool}/{project.job_id}"
                entry["profile"] = f"{controller_token}/profile.yml"
                entry["state_root"] = f"{controller_token}/state"
                entry["lock_root"] = f"{controller_token}/locks"
                entry["transaction_root"] = f"{controller_token}/transactions"
                entry["output_root"] = job_token
                if workflow_id == "bic":
                    entry["memory_root"] = f"{job_token}/memory"
                    entry["publication_root"] = f"{job_token}/generations"
                else:
                    entry.pop("memory_root", None)
                    entry.pop("publication_root", None)
            else:
                inactive_token = f"@system/jobs/inactive/{project.tool}/{project.job_id}/{workflow_id}"
                entry["state_root"] = f"{inactive_token}/state"
                entry["lock_root"] = f"{inactive_token}/locks"
                entry["transaction_root"] = f"{inactive_token}/transactions"
                entry["output_root"] = f"{inactive_token}/output"
                if workflow_id == "bic":
                    entry["memory_root"] = f"{inactive_token}/memory"
                    entry["publication_root"] = f"{inactive_token}/generations"
                else:
                    entry.pop("memory_root", None)
                    entry.pop("publication_root", None)
            workflow_data[workflow_id] = entry
        raw["workflows"] = workflow_data

        # Report language is immutable Job-owned configuration at runtime. The global
        # Operator language is only the creation default for new Jobs; interface language
        # and optional downstream secondary rendering remain independent.
        reporting_project_id = (
            project.bindings.get("generated_target") if project.tool == "bic"
            else project.output_project if project.tool == "pcc"
            else project.bindings.get("wip")
        )
        human = dict(require_mapping(raw.get("human_output", {}), "human_output"))
        primary = project.primary_report_language
        secondary = project.secondary_report_language
        bilingual = bool(secondary and secondary != primary)
        logs = dict(require_mapping(human.get("logs_and_reports", {}), "human_output.logs_and_reports"))
        logs.update({"primary_language": primary, "secondary_language": secondary, "bilingual": bilingual})
        human["logs_and_reports"] = logs
        challenges = dict(require_mapping(human.get("translation_challenges", {}), "human_output.translation_challenges"))
        challenges.update({"primary_language": primary, "secondary_language": secondary, "bilingual": bilingual})
        human["translation_challenges"] = challenges
        human["operator_language"] = primary
        raw["human_output"] = human

        raw["runtime_context"] = {
            "kind": "JOB",
            "job_id": project.job_id,
            "tool": project.tool,
            "configuration_revision": project.configuration_revision,
            "original_language_resources": active_ol_provenance(self.sage_root),
            "reporting_project": reporting_project_id,
            "report_language": primary,
            "secondary_report_language": secondary,
        }
        atomic_write_text(project.runtime_settings_path, _safe_yaml(raw))
        # Validate immediately so a broken project cannot become active silently.
        load_ecosystem(project.runtime_settings_path)
        return project.runtime_settings_path

    def attach_pcc_wip(self, project: Job, wip_id: str) -> Job:
        """Bind a WIP once to a PCC Job created without one (plan D16); the Job ID does not change.

        The attachment is recorded in the Job manifest (``wip_attached``: Project and time) and can never be
        repeated or undone; a different WIP needs a new Job.
        """
        current = self.load_job(project.job_id, tool=project.tool)
        if current.tool != "pcc":
            raise ValidationError("Only a PCC Job can attach a WIP", code="JOB_BINDING_REVISION_UNSUPPORTED")
        raw = load_yaml(current.manifest_path)
        if current.bindings.get("wip") or raw.get("wip_attached"):
            raise ValidationError(
                f"PCC Job {current.job_id} already has a WIP; a WIP can be attached only once",
                code="PCC_WIP_ALREADY_BOUND",
                next_action="Create a new PCC Job to check another WIP.",
            )
        nonclosed = self.open_run_ids(current)
        if nonclosed:
            raise ValidationError("Cannot attach a WIP while a Run is open", code="JOB_DEFAULTS_RUN_OPEN",
                                  details={"run_ids": nonclosed})
        bindings = {**current.bindings, "wip": wip_id}
        _validate_pcc_roles(current.job_id, bindings)
        self._validate_project_bindings(tool="pcc", job_id=current.job_id, bindings=bindings,
                                        profiles=dict(current.profiles))
        self._require_pcc_target_language(wip_id, current.defaults["target_language"])
        raw["bindings"] = bindings
        raw["wip_attached"] = {"project_id": wip_id, "attached_utc": _utc_now()}
        raw["configuration_revision"] = int(raw.get("configuration_revision", 1)) + 1
        raw["revised_utc"] = _utc_now()
        atomic_write_text(current.manifest_path, _safe_yaml(raw))
        updated = self.load_job(current.job_id, tool="pcc")
        atomic_write_text(updated.root / "README.md", self._render_project_readme(raw))
        self.write_runtime_files(updated)
        return self.load_job(current.job_id, tool="pcc")

    def open_run_ids(self, project: Job) -> list[str]:
        """Return the IDs of the Job's Runs that are not closed."""
        return [run.run_id for run in self.list_runs(project) if run.status not in RUN_CLOSED_STATUSES]

    def ensure_runtime_files(self, project: Job) -> Path:
        """Refresh and validate derived Job runtime files against current SAGE configuration."""
        if not project.reporting_contract_persisted:
            # One deterministic compatibility upgrade converts a legacy implicit-primary
            # Job into the explicit Job-owned contract before any governed task can run.
            upgraded = self.revise_job(
                project,
                reporting={
                    "primary_language": project.primary_report_language,
                    "secondary_language": project.secondary_report_language,
                },
            )
            return upgraded.runtime_settings_path
        return self.write_runtime_files(project)

    def active_jobs(self) -> dict[str, str | None]:
        """Return active Job selections."""
        value: dict[str, Any] = {}
        if self.active_jobs_path.is_file():
            try:
                loaded = json.loads(self.active_jobs_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    value = loaded
            except (OSError, json.JSONDecodeError):
                value = {}
        tools = list(TOOL_IDS)
        tools.extend(tool for tool in ("rtc", "stc") if tool in value)
        return {tool: value.get(tool) if isinstance(value.get(tool), str) else None for tool in tools}

    def stale_active_job_pointers(self) -> dict[str, str]:
        """Return active pointers whose operator-facing Job manifest is unavailable."""
        stale: dict[str, str] = {}
        for tool, job_id in self.active_jobs().items():
            if not job_id:
                continue
            try:
                manifest = self.job_root(tool, job_id) / "job.yml"
            except ValidationError:
                stale[tool] = job_id
                continue
            if not manifest.is_file():
                stale[tool] = job_id
        return stale

    def set_active_job(self, tool: str, job_id: str | None) -> dict[str, str | None]:
        """Set the active Job for one workflow."""
        normalized = tool.strip().lower()
        if normalized not in PERSISTED_JOB_TOOLS:
            raise ValidationError(f"Unsupported tool: {tool}")
        state = self.active_jobs()
        if job_id is not None:
            project = self.load_job(job_id, tool=normalized)
            if project.status != "ACTIVE":
                raise ValidationError(f"Cannot activate {project.status.lower()} Job: {job_id}")
            self.ensure_runtime_files(project)
            state[normalized] = project.job_id
        else:
            state[normalized] = None
        atomic_write_json(
            self.active_jobs_path,
            {"schema_version": "1.0", **state, "updated_utc": _utc_now()},
        )
        return state

    def active_job(self, tool: str) -> Job | None:
        """Return the active Job without letting a stale pointer block recovery UI."""
        normalized = tool.strip().lower()
        job_id = self.active_jobs().get(normalized)
        if not job_id:
            return None
        # Preserve stale pointer/controller evidence for explicit recovery, but do not
        # let a missing operator-facing Job manifest make all of SAGE unstartable.
        try:
            manifest = self.job_root(normalized, job_id) / "job.yml"
        except ValidationError:
            return None
        if not manifest.is_file():
            return None
        try:
            return self.load_job(job_id, tool=normalized)
        except SageError:
            return None

    def create_run(
        self,
        project: Job,
        *,
        operation: str,
        scope: str,
        focus: str | None = None,
        check_type: str | None = None,
        initialize_run: Callable[[Path], None] | None = None,
        replace_active_run_id: str | None = None,
        reuse_from_run_id: str | None = None,
    ) -> Run:
        """Create one deterministic Run and make it current for the selected Job.

        An RTC or STC Run may reuse finished units of an earlier Run (``unit_reuse``): the Run it replaces
        (``reuse_from_run_id``), or else the newest earlier Run for the same request when that Run was terminated.
        """
        # Each tool accepts only its own operations; NCA and PCC also require a sealing initializer.
        normalized_operation = operation.strip().lower()
        expected_operation = {"rtc": "rtc", "stc": "stc", "nca": "numbers"}.get(project.tool)
        if expected_operation and normalized_operation != expected_operation:
            raise ValidationError(
                f"{project.tool.upper()} Job can create only {expected_operation.upper()} Runs",
                code="JOB_OPERATION_MISMATCH",
            )
        if project.tool == "pcc" and normalized_operation not in PCC_RUN_OPERATIONS:
            raise ValidationError(
                "PCC Job can create only TERMS or CHECK Runs",
                code="JOB_OPERATION_MISMATCH",
            )
        if project.tool == "nca" and initialize_run is None:
            raise ValidationError(
                "NCA Run creation requires its atomic policy initializer",
                code="NCA_RUN_SNAPSHOT_REQUIRED",
            )
        if project.tool == "pcc" and initialize_run is None:
            raise ValidationError(
                "PCC Run creation requires its sealed snapshot initializer",
                code="PCC_RUN_SNAPSHOT_REQUIRED",
            )

        canonical_scope = validate_scripture_scope(
            scope, workflow=project.tool, operation=normalized_operation,
        ).label()
        lock_path = project.controller_root / "locks" / "run-create.lock"
        with WorkspaceLock(lock_path, f"{project.tool.upper()}_RUN_CREATE"):
            if project.tool == "pcc":
                active = self.active_run(project)
                if active is not None and active.status not in RUN_CLOSED_STATUSES:
                    raise ValidationError(
                        f"PCC Job already has an active Run: {active.run_id}",
                        code="PCC_RUN_ALREADY_ACTIVE",
                        next_action="Continue or abandon the active Run before starting another.",
                    )
            if project.tool == "nca":
                active = self.active_run(project)
                if active is not None and active.run_id != replace_active_run_id:
                    raise ValidationError(
                        f"NCA Job already has an active Run: {active.run_id}",
                        code="NCA_RUN_ALREADY_ACTIVE",
                        next_action=(
                            "Continue, complete, or abandon the active Run before "
                            "starting another."
                        ),
                    )
                if replace_active_run_id is not None and (
                    active is None or active.run_id != replace_active_run_id
                ):
                    raise ValidationError(
                        "NCA replacement no longer owns the active Run pointer",
                        code="NCA_RUN_ALREADY_ACTIVE",
                    )
            if project.tool in SNAPSHOT_WIP_WORKFLOWS:
                prefix = f"{project.job_id}-"
            else:
                date = datetime.now(timezone.utc).strftime("%Y%m%d")
                prefix = f"{project.job_id}-{date}-"
            reuse_source_run = (
                (reuse_from_run_id or self._terminated_predecessor(
                    project, operation=normalized_operation, scope=canonical_scope, focus=focus, check_type=check_type
                ))
                if project.tool in REUSE_WORKFLOWS
                else None
            )
            run_root = project.root / "runs"
            existing = [path.name for path in run_root.glob(f"{prefix}*") if path.is_dir()]
            sequences: list[int] = []
            for value in existing:
                try:
                    sequences.append(int(value.rsplit("-", 1)[1]))
                except (ValueError, IndexError):
                    continue
            run_id = f"{prefix}{(max(sequences, default=0) + 1):03d}"
            root = run_root / run_id
            try:
                if project.tool in SNAPSHOT_WIP_WORKFLOWS:
                    seal_run_snapshot(
                        project.root / "snapshot",
                        root / "snapshot",
                        run_id=run_id,
                        require_file_inventory=project.tool == "nca",
                    )
                for relative in ("tasks", "plans", "diagnostics", "validation"):
                    (root / relative).mkdir(parents=True, exist_ok=True)
                if reuse_source_run:
                    write_reuse_source(
                        root,
                        source_run_id=reuse_source_run,
                        reason="REPLACES_RUN" if reuse_from_run_id else "AFTER_TERMINATED_RUN",
                    )
                if initialize_run is not None:
                    initialize_run(root)
                now = _utc_now()
                payload = {
                    "schema_version": RUN_SCHEMA_VERSION,
                    "run_id": run_id,
                    "tool": project.tool,
                    "job_id": project.job_id,
                    "operation": normalized_operation,
                    "scope": canonical_scope,
                    "focus": focus.strip() if isinstance(focus, str) and focus.strip() else None,
                    "check_type": check_type.strip().upper() if isinstance(check_type, str) and check_type.strip() else None,
                    "status": "NEW",
                    "current_stage": "NEW",
                    "result": None,
                    "result_reason": None,
                    "task_manifests": [],
                    "plan_path": None,
                    "approved_work_plan_path": None,
                    "created_utc": now,
                    "updated_utc": now,
                }
                atomic_write_json(root / "run.json", payload)
                atomic_write_json(root / "status.json", payload)
                atomic_write_json(
                    project.controller_state_root / "active-run.json",
                    {
                        "schema_version": "1.0",
                        "tool": project.tool,
                        "job_id": project.job_id,
                        "run_id": run_id,
                        "updated_utc": now,
                    },
                )
                self.set_last_run(project.tool, project.job_id, run_id)
            except Exception:
                if root.exists():
                    shutil.rmtree(root)
                raise
        return self.load_run(project, run_id)

    def _terminated_predecessor(
        self, project: Job, *, operation: str, scope: str, focus: str | None, check_type: str | None
    ) -> str | None:
        """Return the newest earlier Run for the same request when it was terminated, else None."""
        wanted_focus = focus.strip() if isinstance(focus, str) and focus.strip() else None
        wanted_check = check_type.strip().upper() if isinstance(check_type, str) and check_type.strip() else None
        try:
            for run in self.list_runs(project, include_archived=False):
                if run.operation != operation or not scripture_scopes_equal(run.scope, scope, workflow=project.tool):
                    continue
                if run.focus != wanted_focus or run.check_type != wanted_check:
                    continue
                return run.run_id if run.status == "TERMINATED" else None
        except SageError:
            # An unreadable earlier Run offers nothing to reuse; the new Run simply runs every unit.
            return None
        return None

    def restart_bic_scope(self, project: Job, *, scope: str) -> Run:
        """Abandon incomplete BIC analytical Runs for one scope and create a clean replacement."""
        if project.tool != "bic":
            raise ValidationError("Restart Scope is a BIC-only analytical operation")
        scope = validate_scripture_scope(scope, workflow='bic').label()
        for run in self.list_runs(project, include_archived=False):
            if run.operation == "bic" and scripture_scopes_equal(run.scope, scope, workflow='bic') and run.status not in {"COMPLETE", "ARCHIVED", "ABANDONED"}:
                self.update_run(run, status="ABANDONED", current_stage="ABANDONED")
        return self.create_run(project, operation="bic", scope=scope)

    def restart_run(self, project: Job, run: Run) -> Run:
        """Preserve an incomplete Run as abandoned and recreate its operator request."""
        if run.job_id != project.job_id or run.tool != project.tool:
            raise ValidationError("Run restart requires its owning Job")
        if project.tool == "nca":
            from .nca import restart_nca_run

            return restart_nca_run(
                load_ecosystem(self.settings_path), job=project, run=run
            )
        if project.tool == "pcc":
            from .pcc.run import run_initializer

            if run.status in RUN_CLOSED_STATUSES:
                raise ValidationError(
                    f"Cannot restart a {run.status.lower()} Run; start a new Run instead"
                )
            self.update_run(run, status="ABANDONED", current_stage="ABANDONED")
            config = load_ecosystem(self.ensure_runtime_files(project))
            replacement = self.create_run(
                project,
                operation=run.operation,
                scope=run.scope,
                initialize_run=run_initializer(config, project, operation=run.operation, scope=run.scope),
            )
            return replacement
        if run.status in RUN_CLOSED_STATUSES:
            raise ValidationError(
                f"Cannot restart a {run.status.lower()} Run; start a new task instead"
            )
        # The replacement plans from the current inputs and reuses every unit whose model input is unchanged.
        replacement = self.create_run(
            project,
            operation=run.operation,
            scope=run.scope,
            focus=run.focus,
            check_type=run.check_type,
            reuse_from_run_id=run.run_id,
        )
        self.update_run(run, status="ABANDONED", current_stage="ABANDONED")
        self.set_active_run(project, replacement.run_id)
        self.set_last_run(project.tool, project.job_id, replacement.run_id)
        return replacement

    def _run_location(self, project: Job, run_id: str) -> tuple[Path, Path]:
        """Return the current Run root and manifest path after existence validation."""
        root = project.root / "runs" / run_id
        manifest = root / "run.json"
        if not manifest.is_file():
            raise ConfigurationError(f"Run not found: {run_id}", code="RUN_STATE_INVALID")
        return root, manifest

    def _resolve_run_artifact(self, value: str, label: str) -> Path:
        """Resolve portable Run paths and rebase recognized legacy localdata paths."""
        try:
            return resolve_persisted_path(self.sage_root, value, label)
        except StorageError as exc:
            raise ConfigurationError(str(exc), code="RUN_STATE_INVALID") from exc

    def load_run(self, project: Job, run_id: str) -> Run:
        """Load one current Run."""
        run = validate_context_id(run_id, "run_id")
        assert run is not None
        root, manifest = self._run_location(project, run)
        raw = load_json(manifest)
        if require_string(raw.get("run_id"), "run run_id") != run:
            raise ConfigurationError(f"Run manifest identity mismatch: {run}", code="RUN_STATE_INVALID")
        if require_string(raw.get("job_id"), "run job_id") != project.job_id:
            raise ConfigurationError(f"Run belongs to another Job: {run}", code="RUN_STATE_INVALID")
        task_values = raw.get("task_manifests", []) or []
        if not isinstance(task_values, list) or any(not isinstance(item, str) for item in task_values):
            raise ConfigurationError("run task_manifests must be a list of paths", code="RUN_STATE_INVALID")
        result_value = str(raw.get("result") or "").upper() or None
        result_reason = str(raw.get("result_reason") or "").upper() or None
        if result_value and result_value not in {"DONE", "FAILED", "BLOCKED", "CANCELLED"}:
            raise ConfigurationError(f"Unsupported Run result: {result_value}", code="RUN_STATE_INVALID")
        if result_value == "BLOCKED" and not result_reason:
            raise ConfigurationError("BLOCKED Run result requires result_reason", code="RUN_STATE_INVALID")
        resolved_tasks = tuple(
            str(self._resolve_run_artifact(value, "run task manifest"))
            for value in task_values
        )
        plan_path = (
            str(self._resolve_run_artifact(str(raw["plan_path"]), "run plan"))
            if raw.get("plan_path")
            else None
        )
        approved_work_plan_path = (
            str(
                self._resolve_run_artifact(
                    str(raw["approved_work_plan_path"]), "approved work plan"
                )
            )
            if raw.get("approved_work_plan_path")
            else None
        )
        return Run(
            run_id=run,
            tool=require_string(raw.get("tool"), "run tool").lower(),
            job_id=project.job_id,
            operation=require_string(raw.get("operation"), "run operation").lower(),
            scope=require_string(raw.get("scope"), "run scope"),
            focus=str(raw["focus"]) if raw.get("focus") else None,
            check_type=str(raw["check_type"]) if raw.get("check_type") else None,
            status=require_string(raw.get("status", "NEW"), "run status").upper(),
            current_stage=require_string(raw.get("current_stage", "NEW"), "run current_stage").upper(),
            result=result_value,
            result_reason=result_reason,
            task_manifests=resolved_tasks,
            plan_path=plan_path,
            approved_work_plan_path=approved_work_plan_path,
            created_utc=require_string(raw.get("created_utc"), "run created_utc"),
            updated_utc=require_string(raw.get("updated_utc"), "run updated_utc"),
            root=root,
        )

    def update_run(self, run: Run, **changes: Any) -> Run:
        """Update bounded Run state after strictly reopening its Job."""
        return self._update_run_for_job(self.load_job(run.job_id, tool=run.tool), run, **changes)

    def _update_run_for_job(self, project: Job, run: Run, **changes: Any) -> Run:
        """Update bounded state for a Job already validated by the owning controller."""
        if project.job_id != run.job_id or project.tool != run.tool:
            raise ValidationError("Run update belongs to another Job", code="NCA_TASK_BINDING_INVALID")
        raw = load_json(run.manifest_path)
        allowed = {
            "status", "current_stage", "result", "result_reason", "task_manifests",
            "plan_path", "approved_work_plan_path", "focus", "check_type", "notes",
        }
        unknown = sorted(set(changes) - allowed)
        if unknown:
            raise ValidationError(f"Unsupported Run updates: {', '.join(unknown)}", code="RUN_UPDATE_INVALID")
        for key, value in changes.items():
            raw[key] = list(value) if key == "task_manifests" and isinstance(value, tuple) else value
        task_values = raw.get("task_manifests", []) or []
        raw["task_manifests"] = [
            declare_governed_path(
                self.sage_root,
                self._resolve_run_artifact(str(value), "run task manifest"),
                "run task manifest",
            )
            for value in task_values
        ]
        for key, label in (
            ("plan_path", "run plan"),
            ("approved_work_plan_path", "approved work plan"),
        ):
            if raw.get(key):
                raw[key] = declare_governed_path(
                    self.sage_root,
                    self._resolve_run_artifact(str(raw[key]), label),
                    label,
                )
        status = str(raw.get("status") or "").upper()
        explicit_result = str(raw.get("result") or "").upper()
        if not explicit_result:
            if status in RUN_COMPLETED_STATUSES:
                raw["result"] = "DONE"
            elif status in {"ABANDONED", "TERMINATED"}:
                raw["result"] = "CANCELLED"
            elif status == "FAILED":
                raw["result"] = "FAILED"
            elif status == "BLOCKED":
                raw["result"] = "BLOCKED"
        result = str(raw.get("result") or "").upper()
        if result and result not in {"DONE", "FAILED", "BLOCKED", "CANCELLED"}:
            raise ValidationError(f"Unsupported Run result: {result}", code="RUN_UPDATE_INVALID")
        if result == "BLOCKED" and not str(raw.get("result_reason") or "").strip():
            raise ValidationError("BLOCKED Run result requires result_reason", code="RUN_UPDATE_INVALID")
        raw["updated_utc"] = _utc_now()
        atomic_write_json(run.manifest_path, raw)
        atomic_write_json(run.status_path, raw)
        if status in RUN_CLOSED_STATUSES:
            # Completion may occur outside the menu. Reconcile the Job-local
            # pointer here so every caller observes the same lifecycle state.
            self.active_run(project)
        self.set_last_run(run.tool, run.job_id, run.run_id)
        return self.load_run(project, run.run_id)

    def list_runs(self, project: Job, *, include_archived: bool = True) -> list[Run]:
        """List current Runs for one Job."""
        result: list[Run] = []
        for path in sorted((project.root / "runs").glob("*/run.json"), reverse=True):
            run = self.load_run(project, path.parent.name)
            if include_archived or run.status not in {"ARCHIVED", "ABANDONED"}:
                result.append(run)
        return result

    def active_run(self, project: Job) -> Run | None:
        """Return the active non-closed Run for one Job and discard stale pointers."""
        path = project.controller_state_root / "active-run.json"
        if not path.is_file():
            return None
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        run_id = value.get("run_id") if isinstance(value, dict) else None
        if not isinstance(run_id, str):
            return None
        try:
            run = self.load_run(project, run_id)
        except (ConfigurationError, ValidationError):
            return None
        if run.status in RUN_CLOSED_STATUSES:
            path.unlink(missing_ok=True)
            return None
        return run

    def set_active_run(self, project: Job, run_id: str | None) -> None:
        """Set or clear the Job-local active Run pointer."""
        path = project.controller_state_root / "active-run.json"
        if run_id is None:
            path.unlink(missing_ok=True)
            return
        run = self.load_run(project, run_id)
        if run.status in RUN_CLOSED_STATUSES:
            raise ValidationError(
                f"Cannot make a {run.status.lower()} Run active; open it from Run history instead"
            )
        atomic_write_json(
            path,
            {"schema_version": "1.0", "tool": project.tool, "job_id": project.job_id, "run_id": run.run_id, "updated_utc": _utc_now()},
        )
        self.set_last_run(project.tool, project.job_id, run.run_id)

    def set_last_run(self, tool: str, job_id: str, run_id: str) -> None:
        """Persist the global resume pointer for one current Job/Run pair."""
        atomic_write_json(
            self.last_run_path,
            {"schema_version": "1.0", "tool": tool, "job_id": job_id, "run_id": run_id, "updated_utc": _utc_now()},
        )

    def last_run(self) -> tuple[Job, Run] | None:
        """Return the most recent Run."""
        path = self.last_run_path
        if not path.is_file():
            return None
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        if not isinstance(value, dict):
            return None
        try:
            project = self.load_job(str(value["job_id"]), tool=str(value["tool"]))
            run = self.load_run(project, str(value["run_id"]))
        except (KeyError, ConfigurationError, ValidationError):
            return None
        return project, run


    def bootstrap_default_jobs(self) -> list[Job]:
        """Create deterministic Jobs from the configured workflow bindings and evaluation set."""
        config = load_ecosystem(self.settings_path)
        created: list[Job] = []
        bic_profile = self._base_profile("bic", config.raw)
        bic_bindings = require_mapping(bic_profile.get("bindings"), "BIC bindings")
        bic_output = require_string(bic_bindings.get("GENERATED_TARGET"), "BIC GENERATED_TARGET")
        bic_source = require_string(bic_bindings.get("CONTENT_SOURCE"), "BIC CONTENT_SOURCE")
        bic_donor = require_string(bic_bindings.get("LEXICAL_DONOR"), "BIC LEXICAL_DONOR")
        bic_id = default_job_name("bic", bic_output, bic_source, bic_donor)
        created.append(
            self.create_job(
                tool="bic",
                job_id=bic_id,
                display_name=f"{_resource_slug(bic_source).upper()} to {_resource_slug(bic_output).upper()}",
                bindings={
                    "content_source": bic_source,
                    "lexical_donor": bic_donor,
                    "generated_target": bic_output,
                    **({"original_language_greek": str(bic_bindings["ORIGINAL_LANGUAGE_GREEK"])} if bic_bindings.get("ORIGINAL_LANGUAGE_GREEK") else {}),
                    **({"original_language_hebrew": str(bic_bindings["ORIGINAL_LANGUAGE_HEBREW"])} if bic_bindings.get("ORIGINAL_LANGUAGE_HEBREW") else {}),
                },
                profiles={
                    "source_grammar": config.project(bic_source).profile_ref,
                    "target_grammar": config.project(bic_output).profile_ref,
                },
                defaults={
                    "challenge_language": config.human_output.translation_challenges.primary_language,
                    "report_language": config.human_output.logs_and_reports.primary_language,
                    "publication_enabled": True,
                },
            )
        )

        # Retain deterministic legacy fixtures for sealed pre-RTC/STC Jobs only.
        saw_profile = self._base_profile("saw", config.raw)
        saw_bindings = require_mapping(saw_profile.get("bindings"), "legacy analysis bindings")
        greek = str(saw_bindings["ORIGINAL_LANGUAGE_GREEK"]) if saw_bindings.get("ORIGINAL_LANGUAGE_GREEK") else None
        hebrew = str(saw_bindings["ORIGINAL_LANGUAGE_HEBREW"]) if saw_bindings.get("ORIGINAL_LANGUAGE_HEBREW") else None
        pairs: list[tuple[str, str]] = [
            (
                require_string(saw_bindings.get("WIP"), "legacy analysis WIP"),
                require_string(saw_bindings.get("REFERENCE"), "legacy analysis REFERENCE"),
            )
        ]
        for evaluation_set in config.evaluation_sets.values():
            pairs.extend((entry.output_project, entry.contemporary_source) for entry in evaluation_set.entries)
        seen: set[tuple[str, str]] = set()
        for output, source in pairs:
            if (output, source) in seen:
                continue
            seen.add((output, source))
            job_id = default_job_name("saw", output, source)
            created.append(
                self.create_job(
                    tool="saw",
                    job_id=job_id,
                    display_name=f"{_resource_slug(output).upper()} reviewed against {_resource_slug(source).upper()}",
                    bindings={
                        "wip": output,
                        "reference": source,
                        **({"original_language_greek": greek} if greek else {}),
                        **({"original_language_hebrew": hebrew} if hebrew else {}),
                    },
                    profiles={"target_grammar": config.project(output).profile_ref},
                    defaults={
                        "report_language": config.human_output.logs_and_reports.primary_language,
                    },
                )
            )
        active = self.active_jobs()
        for tool in TOOL_IDS:
            if not active.get(tool):
                candidates = [project for project in created if project.tool == tool]
                if candidates:
                    self.set_active_job(tool, candidates[0].job_id)
        for project in created:
            self.write_runtime_files(project)
        return created

    def write_setup_state(self, payload: dict[str, Any]) -> None:
        """Manage `write setup state` for Job-scoped state and storage."""
        atomic_write_json(
            self.setup_state_path,
            {"schema_version": "1.0", **payload, "updated_utc": _utc_now()},
        )

    def record_cue(self, event: str, **payload: Any) -> None:
        """Append one high-level operator cue without duplicating workflow transaction journals."""
        append_event(
            self.operator_cues_path,
            {
                "schema_version": "1.0",
                "event": event.strip().upper(),
                "updated_utc": _utc_now(),
                **payload,
            },
        )

    def setup_state(self) -> dict[str, Any] | None:
        """Manage `setup state` for Job-scoped state and storage."""
        if not self.setup_state_path.is_file():
            return None
        try:
            value = json.loads(self.setup_state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        return dict(value) if isinstance(value, dict) else None
