"""SAGE model qualification, reasoning policy, live catalog caching, and recommendations."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

from .atomic import atomic_write_json
from .errors import ConfigurationError, ValidationError
from .storage import storage_layout
from .executors.base import ProviderStatus


@dataclass(frozen=True)
class ModelRecommendation:
    """One deterministic SAGE model/reasoning recommendation."""

    workflow: str
    operation: str
    task_profile: str
    complexity: str
    model: str
    display_name: str
    reasoning_effort: str | None
    conditional_second_pass_reasoning_effort: str | None
    qualification_status: str
    qualification_basis: str
    account_plan_type: str | None
    selection_basis: str

    def to_dict(self) -> dict[str, Any]:
        """Render the recommendation for CLI output and execution receipts."""
        return {
            "workflow": self.workflow,
            "operation": self.operation,
            "task_profile": self.task_profile,
            "complexity": self.complexity,
            "model": self.model,
            "display_name": self.display_name,
            "reasoning_effort": self.reasoning_effort,
            "conditional_second_pass_reasoning_effort": self.conditional_second_pass_reasoning_effort,
            "qualification_status": self.qualification_status,
            "qualification_basis": self.qualification_basis,
            "account_plan_type": self.account_plan_type,
            "selection_basis": self.selection_basis,
        }


def _utc_now() -> str:
    """Return a stable UTC timestamp for non-secret model-catalog provenance."""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def model_policy_path(root: Path) -> Path:
    """Return the release-governed model policy path."""
    return root.resolve() / "system" / "config" / "model-policy.yml"


def load_model_policy(root: Path) -> dict[str, Any]:
    """Load and minimally validate the release-governed model policy."""
    path = model_policy_path(root)
    if not path.is_file():
        raise ConfigurationError(f"Missing SAGE model policy: {path}", code="MODEL_POLICY_INVALID")
    try:
        value = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise ConfigurationError(f"Invalid SAGE model policy: {path}: {exc}", code="MODEL_POLICY_INVALID") from exc
    if not isinstance(value, dict) or str(value.get("schema_version")) != "2.0":
        raise ConfigurationError("SAGE model policy must be schema_version 2.0", code="MODEL_POLICY_INVALID")
    required = (
        "qualification_policy_version",
        "unknown_route_status",
        "accepted_operational_statuses",
        "provisional_routing",
        "recommendation_order",
        "skill_routes",
    )
    missing = [field for field in required if field not in value]
    if missing:
        raise ConfigurationError("SAGE model policy is missing: " + ", ".join(missing), code="MODEL_POLICY_INVALID")
    if value.get("unknown_route_status") != "UNASSESSED":
        raise ConfigurationError(
            "SAGE model policy unknown_route_status must be UNASSESSED",
            code="MODEL_POLICY_INVALID",
        )
    if value.get("accepted_operational_statuses") != ["RECOMMENDED", "QUALIFIED"]:
        raise ConfigurationError(
            "SAGE model policy accepted_operational_statuses must be RECOMMENDED, QUALIFIED",
            code="MODEL_POLICY_INVALID",
        )
    provisional = value.get("provisional_routing")
    if not isinstance(provisional, dict):
        raise ConfigurationError("SAGE model policy provisional_routing must be an object", code="MODEL_POLICY_INVALID")
    if "enabled_release_states" in provisional:
        raise ConfigurationError(
            "SAGE model policy provisional routing must not use a release-state gate", code="MODEL_POLICY_INVALID"
        )
    if provisional.get("no_data_qualification_status") != "PROVISIONAL_UNQUALIFIED":
        raise ConfigurationError(
            "SAGE model policy provisional no-data status must be PROVISIONAL_UNQUALIFIED", code="MODEL_POLICY_INVALID"
        )
    defaults = provisional.get("default_reasoning_by_provider")
    prohibited = provisional.get("prohibited_reasoning_by_provider")
    if not isinstance(defaults, dict) or not defaults:
        raise ConfigurationError(
            "SAGE model policy provisional provider defaults must be a non-empty object", code="MODEL_POLICY_INVALID"
        )
    if not isinstance(prohibited, dict):
        raise ConfigurationError(
            "SAGE model policy provisional prohibited reasoning must be an object", code="MODEL_POLICY_INVALID"
        )
    if provisional.get("known_negative_effect") != "BLOCK":
        raise ConfigurationError("SAGE model policy known negative routes must BLOCK", code="MODEL_POLICY_INVALID")
    if provisional.get("stale_evidence_effect") != "BLOCK":
        raise ConfigurationError("SAGE model policy stale route evidence must BLOCK", code="MODEL_POLICY_INVALID")
    routes = value.get("skill_routes")
    if not isinstance(routes, dict) or not routes:
        raise ConfigurationError(
            "SAGE model policy skill_routes must be a non-empty object",
            code="MODEL_POLICY_INVALID",
        )
    registry_path = root.resolve() / "system" / "config" / "skills.json"
    try:
        registry = json.loads(registry_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigurationError(
            f"Invalid SAGE Skill registry: {registry_path}: {exc}",
            code="MODEL_POLICY_INVALID",
        ) from exc
    registered = set((registry.get("skills") or {}).keys()) if isinstance(registry, dict) else set()
    if set(routes) != registered:
        raise ConfigurationError(
            "SAGE model policy routes must exactly match the registered Skill IDs",
            code="MODEL_POLICY_INVALID",
        )
    return value


def catalog_cache_path(root: Path, provider: str = "codex") -> Path:
    """Return the operator-state path for one non-secret provider capability snapshot."""
    return storage_layout(root).state_root / "model-catalog" / f"{provider}.json"


def _catalog_shape(models: Any) -> dict[str, list[str]]:
    """Return ``{model: [reasoning efforts]}`` from snapshot rows or live capabilities."""
    shape: dict[str, list[str]] = {}
    for item in models or ():
        row = item.to_dict() if hasattr(item, "to_dict") else item
        if not isinstance(row, dict) or not row.get("model") or row.get("hidden"):
            continue
        efforts = [
            str(option.get("reasoning_effort"))
            for option in row.get("supported_reasoning_efforts") or ()
            if isinstance(option, dict) and option.get("reasoning_effort")
        ]
        shape[str(row["model"])] = efforts
    return shape


def diff_catalog_shape(previous: dict[str, list[str]], current: dict[str, list[str]]) -> dict[str, Any]:
    """Return the models and reasoning levels added or removed between two catalog shapes."""
    return {
        "added_models": sorted(set(current) - set(previous)),
        "removed_models": sorted(set(previous) - set(current)),
        "added_efforts": {
            model: [value for value in current[model] if value not in previous[model]]
            for model in sorted(set(current) & set(previous))
            if any(value not in previous[model] for value in current[model])
        },
        "removed_efforts": {
            model: [value for value in previous[model] if value not in current[model]]
            for model in sorted(set(current) & set(previous))
            if any(value not in current[model] for value in previous[model])
        },
    }


def describe_catalog_change(change: dict[str, Any] | None) -> list[str]:
    """Return operator-facing lines for a recorded catalog change; empty when there is none."""
    if not isinstance(change, dict):
        return []
    lines = [f"Model list changed {str(change.get('detected_utc') or 'UNKNOWN')[:10]}:"]
    if change.get("added_models"):
        lines.append(f"  New models: {', '.join(change['added_models'])}")
    for model, efforts in (change.get("added_efforts") or {}).items():
        lines.append(f"  New reasoning levels on {model}: {', '.join(efforts)}")
    if change.get("removed_models"):
        lines.append(f"  No longer offered: {', '.join(change['removed_models'])}")
    for model, efforts in (change.get("removed_efforts") or {}).items():
        lines.append(f"  Reasoning levels removed from {model}: {', '.join(efforts)}")
    lines.append("  New models and levels are UNQUALIFIED until evaluated; automatic routing keeps its current choices.")
    return lines


def cache_provider_catalog(root: Path, status: ProviderStatus) -> Path:
    """Persist a non-secret provider capability snapshot and record what changed since the last one.

    The first snapshot is a baseline and records no change. Later snapshots keep ``last_change`` (the
    most recent difference in models or reasoning levels, with the provider CLI and SAGE versions it was
    seen under) until a newer difference replaces it. New routes stay unqualified: a change here never
    adds or alters qualification evidence.
    """
    from . import __version__

    path = catalog_cache_path(root, status.provider)
    path.parent.mkdir(parents=True, exist_ok=True)
    previous = load_cached_catalog(root, status.provider)
    now = _utc_now()
    shape = _catalog_shape(status.model_capabilities)
    last_change = (previous or {}).get("last_change")
    if previous is not None:
        delta = diff_catalog_shape(_catalog_shape(previous.get("models")), shape)
        if any(delta.values()):
            old_runtime = previous.get("provider_runtime_version")
            old_sage = previous.get("sage_version")
            if old_runtime != status.version:
                trigger = "PROVIDER_CLI_VERSION"
            elif old_sage != __version__:
                trigger = "SAGE_VERSION"
            else:
                trigger = "PROVIDER_CATALOG"
            last_change = {
                "detected_utc": now,
                "trigger": trigger,
                "previous_provider_runtime_version": old_runtime,
                "previous_sage_version": old_sage,
                **delta,
            }
    payload = {
        "schema_version": "1.1",
        "queried_utc": now,
        "provider": status.provider,
        "provider_runtime_version": status.version,
        "sage_version": __version__,
        "auth_mode": status.auth_mode,
        "account_plan_type": status.account_plan_type,
        "ready": status.ready,
        "selected_model": status.selected_model,
        "selected_reasoning_effort": status.selected_reasoning_effort,
        "models": [item.to_dict() for item in status.model_capabilities],
        "last_change": last_change,
        "diagnostic": status.diagnostic,
    }
    atomic_write_json(path, payload)
    return path


def load_cached_catalog(root: Path, provider: str = "codex") -> dict[str, Any] | None:
    """Load a previously cached non-secret catalog snapshot when present."""
    path = catalog_cache_path(root, provider)
    if not path.is_file():
        return None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return value if isinstance(value, dict) else None


def skill_id_for_operation(root: Path, workflow: str, operation: str) -> str:
    """Resolve a legacy workflow/operation caller to one exact registered Skill ID."""
    registry_path = root.resolve() / "system" / "config" / "skills.json"
    try:
        registry = json.loads(registry_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigurationError(
            f"Invalid SAGE Skill registry: {registry_path}: {exc}",
            code="SKILL_REGISTRY_INVALID",
        ) from exc
    matches = [
        str(skill_id)
        for skill_id, record in (registry.get("skills") or {}).items()
        if isinstance(record, dict)
        and str(record.get("workflow") or "").strip().lower() == workflow.strip().lower()
        and str(record.get("operation") or "").strip().lower() == operation.strip().lower()
    ]
    if len(matches) != 1:
        raise ValidationError(
            f"No unique registered Skill exists for {workflow}/{operation}",
            code="NO_QUALIFIED_SKILL_ROUTE",
        )
    return matches[0]


def recommend_model(
    *,
    root: Path,
    status: ProviderStatus,
    workflow: str,
    operation: str,
    manifest: dict[str, Any] | None = None,
) -> ModelRecommendation:
    """Adapt a legacy workflow caller to exact registered-Skill route resolution."""
    del manifest  # Complexity cannot replace exact per-Skill qualification.
    from .skill_routing import resolve_skill_route

    skill_id = skill_id_for_operation(root, workflow, operation)
    route = resolve_skill_route(root, skill_id, [status])
    capability = next(
        (
            item
            for item in status.model_capabilities
            if item.model == route.identity.model_id or item.id == route.identity.model_id
        ),
        None,
    )
    display_name = capability.display_name if capability is not None else route.identity.model_id
    reasoning = (
        None if route.identity.reasoning_id == "provider-default" else route.identity.reasoning_id
    )
    provisional = route.qualification == "PROVISIONAL_UNQUALIFIED"
    return ModelRecommendation(
        workflow=workflow,
        operation=operation,
        task_profile=skill_id,
        complexity="PROVISIONAL_NO_DATA" if provisional else "EVIDENCE_QUALIFIED",
        model=route.identity.model_id,
        display_name=display_name,
        reasoning_effort=reasoning,
        conditional_second_pass_reasoning_effort=reasoning,
        qualification_status=route.qualification,
        qualification_basis=(
            f"provisional routing policy {route.routing_basis_sha256}"
            if provisional
            else f"qualification evidence {route.evidence_sha256}"
        ),
        account_plan_type=status.account_plan_type,
        selection_basis=(
            "automatic_no_data_default" if provisional else "exact_skill_qualification"
        ),
    )
