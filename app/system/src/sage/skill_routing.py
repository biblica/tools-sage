"""Provider-neutral, evidence-bound route identity and deterministic Skill resolution."""

from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
from typing import Any, Iterable, Mapping, Protocol, Sequence

from .atomic import atomic_write_json
from .errors import ConfigurationError, ValidationError
from .executors.base import ModelCapability, ProviderStatus
from .model_policy import load_model_policy
from .storage import storage_layout


_COST_RANK = {"LOW": 0, "STANDARD": 1, "HIGH": 2, "UNKNOWN": 3}


def _canonical_sha256(value: Mapping[str, Any]) -> str:
    """Hash one canonical JSON mapping for stable route identity."""
    encoded = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def skill_contract_sha256(skill: Mapping[str, Any]) -> str:
    """Bind qualification to the entrypoint and every declared shared instruction."""
    adapted = str(skill["adapted_sha256"])
    shared = skill.get("shared_references", [])
    if not shared:
        return adapted
    if not isinstance(shared, list) or any(
        not isinstance(item, dict) or not item.get("file") or not item.get("sha256")
        for item in shared
    ):
        raise ConfigurationError(
            "Skill shared_references must contain pinned file records",
            code="SKILL_REGISTRY_INVALID",
        )
    return _canonical_sha256({
        "adapted_sha256": adapted,
        "shared_references": [
            {"file": item["file"], "sha256": item["sha256"]}
            for item in sorted(shared, key=lambda item: item["file"])
        ],
    })


def capability_fingerprint(capability: ModelCapability) -> str:
    """Bind the provider-reported capability fields that can affect route behavior."""
    return _canonical_sha256(
        {
            "id": capability.id,
            "model": capability.model,
            "reasoning_efforts": list(capability.reasoning_efforts),
            "default_reasoning_effort": capability.default_reasoning_effort,
            "input_modalities": list(capability.input_modalities),
            "supports_personality": capability.supports_personality,
            "model_specialty": capability.model_specialty,
            "service_tiers": list(capability.service_tiers),
            "default_service_tier": capability.default_service_tier,
            "identity_strength": capability.identity_strength,
            "cost_class": capability.cost_class,
        }
    )


@dataclass(frozen=True)
class RouteIdentity:
    """Exact provider, model capability, Skill, suite, and policy identity."""

    provider: str
    model_id: str
    capability_fingerprint: str
    reasoning_id: str
    skill_id: str
    skill_sha256: str
    suite_id: str
    suite_sha256: str
    policy_version: str

    @property
    def route_id(self) -> str:
        """Return the stable SHA-256 ID for the complete route identity."""
        return _canonical_sha256(asdict(self))

    def to_dict(self) -> dict[str, Any]:
        """Render the route identity for receipts and status views."""
        return {**asdict(self), "route_id": self.route_id}


@dataclass(frozen=True)
class SkillRoute:
    """One currently executable route plus its qualification provenance."""

    identity: RouteIdentity
    availability: str
    qualification: str
    routing_mode: str
    evidence_sha256: str | None
    selection_mode: str
    routing_basis_sha256: str | None
    provider_runtime_version: str | None
    model_identity_strength: str
    cost_class: str

    def to_dict(self) -> dict[str, Any]:
        """Render one route without losing exact identity fields."""
        return {
            **self.identity.to_dict(),
            "availability": self.availability,
            "qualification": self.qualification,
            "routing_mode": self.routing_mode,
            "evidence_sha256": self.evidence_sha256,
            "selection_mode": self.selection_mode,
            "routing_basis_sha256": self.routing_basis_sha256,
            "provider_runtime_version": self.provider_runtime_version,
            "model_identity_strength": self.model_identity_strength,
            "cost_class": self.cost_class,
        }


def _load_object(path: Path) -> dict[str, Any] | None:
    """Load one optional JSON evidence object, ignoring no malformed evidence."""
    if not path.is_file():
        return None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigurationError(
            f"Invalid model qualification evidence: {path}: {exc}",
            code="QUALIFICATION_EVIDENCE_INVALID",
        ) from exc
    if not isinstance(value, dict):
        raise ConfigurationError(
            f"Model qualification evidence must be an object: {path}",
            code="QUALIFICATION_EVIDENCE_INVALID",
        )
    return value


class QualificationEvidenceRepository(Protocol):
    """Replaceable local API for already verified qualification evidence."""

    def records_for_skill(self, skill_id: str) -> Sequence[Mapping[str, Any]]:
        """Return qualification records bounded to one exact registered Skill."""
        ...


@dataclass(frozen=True)
class LocalQualificationEvidenceRepository:
    """Read bundled seeds and machine-local receipts through the repository contract."""

    root: Path

    def records_for_skill(self, skill_id: str) -> list[dict[str, Any]]:
        """Load one Skill's Core seeds and immutable local receipts in stable path order."""
        root = self.root.expanduser().resolve()
        rows: list[dict[str, Any]] = []
        seed = _load_object(root / "system/config/model-qualification-seeds.json")
        if seed is not None:
            raw_routes = seed.get("routes")
            if not isinstance(raw_routes, list):
                raise ConfigurationError(
                    "model-qualification-seeds.json routes must be a list",
                    code="QUALIFICATION_EVIDENCE_INVALID",
                )
            rows.extend(dict(item) for item in raw_routes if isinstance(item, dict))

        receipt_root = storage_layout(root).state_root / "model-qualification"
        if receipt_root.is_dir():
            for path in sorted(receipt_root.rglob("*.json")):
                receipt = _load_object(path)
                if receipt is None:
                    continue
                raw_routes = receipt.get("routes")
                if isinstance(raw_routes, list):
                    rows.extend(dict(item) for item in raw_routes if isinstance(item, dict))
                elif receipt.get("skill_id"):
                    rows.append(dict(receipt))
        return [row for row in rows if str(row.get("skill_id") or "") == skill_id]


def qualification_evidence_repository(root: Path) -> QualificationEvidenceRepository:
    """Return the default repository behind the resolver's replaceable local API seam."""
    return LocalQualificationEvidenceRepository(root)


def _skill_identity(root: Path, skill_id: str) -> tuple[str, dict[str, Any], dict[str, Any]]:
    """Return the exact adapted Skill hash, policy, and per-Skill route policy."""
    policy = load_model_policy(root)
    route_policy = policy["skill_routes"].get(skill_id)
    if not isinstance(route_policy, dict):
        raise ValidationError(
            f"No routing policy exists for registered Skill {skill_id}",
            code="NO_QUALIFIED_SKILL_ROUTE",
        )
    registry_path = root / "system/config/skills.json"
    try:
        registry = json.loads(registry_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigurationError(
            f"Invalid SAGE Skill registry: {registry_path}: {exc}",
            code="SKILL_REGISTRY_INVALID",
        ) from exc
    skill = (registry.get("skills") or {}).get(skill_id) if isinstance(registry, dict) else None
    if not isinstance(skill, dict) or not str(skill.get("adapted_sha256") or ""):
        raise ValidationError(
            f"Registered Skill identity is unavailable: {skill_id}",
            code="NO_QUALIFIED_SKILL_ROUTE",
        )
    return skill_contract_sha256(skill), policy, route_policy


def _capability_rows(
    statuses: Sequence[ProviderStatus],
) -> Iterable[tuple[ProviderStatus, ModelCapability, str]]:
    """Yield every live advertised capability with its exact fingerprint."""
    for status in statuses:
        for capability in status.model_capabilities:
            yield status, capability, capability_fingerprint(capability)


def _reasoning_index(capability: ModelCapability, reasoning_id: str) -> int | None:
    """Return provider-native reasoning order or the sole provider-default position."""
    if not capability.reasoning_efforts:
        return 0 if reasoning_id == "provider-default" else None
    try:
        return capability.reasoning_efforts.index(reasoning_id)
    except ValueError:
        return None


def _record_identity_matches(
    row: Mapping[str, Any],
    *,
    provider: str,
    capability: ModelCapability,
    fingerprint: str,
    reasoning_id: str,
    skill_id: str,
    skill_sha256: str,
    suite_id: str,
    suite_sha256: str,
    policy_version: str,
) -> bool:
    """Compare all evidence-bound identity fields without aliases or fallback."""
    expected = {
        "provider": provider,
        "model_id": capability.model,
        "capability_fingerprint": fingerprint,
        "reasoning_id": reasoning_id,
        "skill_id": skill_id,
        "skill_sha256": skill_sha256,
        "suite_id": suite_id,
        "suite_sha256": suite_sha256,
        "policy_version": policy_version,
    }
    return all(str(row.get(key) or "") == str(value) for key, value in expected.items())


@dataclass(frozen=True)
class CandidateRouteState:
    """Exact qualification reconciliation state for one Skill and capability snapshot."""

    routes: tuple[SkillRoute, ...]
    exact_but_unavailable: bool
    stale_observed: bool
    adverse_statuses: frozenset[str]
    evidence_present: bool
    # No live model catalog for any provider the evidence names (signed out, CLI missing):
    # the evidence cannot be compared, so it is not stale (RS-6).
    catalog_unavailable: bool = False


def _candidate_skill_routes(
    root: Path,
    skill_id: str,
    statuses: Sequence[ProviderStatus],
    *,
    evidence_repository: QualificationEvidenceRepository | None = None,
) -> CandidateRouteState:
    """Return sorted exact candidates plus unavailable and stale evidence state."""
    root = root.expanduser().resolve()
    skill_sha256, policy, route_policy = _skill_identity(root, skill_id)
    suite_id = str(route_policy.get("suite_id") or "")
    suite_sha256 = str(route_policy.get("suite_sha256") or "")
    policy_version = str(policy.get("qualification_policy_version") or "")
    accepted = {str(value) for value in policy.get("accepted_operational_statuses", [])}
    release_preference = policy.get("release_preference")
    release_preference = release_preference if isinstance(release_preference, dict) else {}
    preferred_providers = [str(value) for value in release_preference.get("providers", [])]
    preferred_models = release_preference.get("models")
    preferred_models = preferred_models if isinstance(preferred_models, dict) else {}
    # Administrative-only reasoning (Codex none/minimal/low, Claude low) never executes a Skill,
    # with or without qualification evidence; such a record is not Skill evidence at all, so it can
    # neither route nor block the no-data fallback.
    prohibited_by_provider = policy["provisional_routing"]["prohibited_reasoning_by_provider"]
    repository = evidence_repository or qualification_evidence_repository(root)
    evidence = [
        dict(row)
        for row in repository.records_for_skill(skill_id)
        if str(row.get("skill_id") or "") == skill_id
        and str(row.get("reasoning_id") or "")
        not in {str(value) for value in prohibited_by_provider.get(str(row.get("provider") or ""), [])}
    ]
    candidates: list[tuple[tuple[Any, ...], SkillRoute]] = []
    exact_but_unavailable = False
    stale_observed = False
    adverse_statuses: set[str] = set()
    exact_evidence_seen = False

    # Keep evidence matching and recommendation ordering in one pass so no
    # status view can accidentally apply weaker identity rules than execution.
    for status, capability, fingerprint in _capability_rows(statuses):
        reasoning_ids = capability.reasoning_efforts or ("provider-default",)
        for reasoning_id in reasoning_ids:
            native_index = _reasoning_index(capability, reasoning_id)
            if native_index is None:
                continue
            related = [
                row
                for row in evidence
                if str(row.get("provider") or "") == status.provider
                and str(row.get("model_id") or "") == capability.model
                and str(row.get("reasoning_id") or "") == reasoning_id
            ]
            exact = [
                row
                for row in related
                if _record_identity_matches(
                    row,
                    provider=status.provider,
                    capability=capability,
                    fingerprint=fingerprint,
                    reasoning_id=reasoning_id,
                    skill_id=skill_id,
                    skill_sha256=skill_sha256,
                    suite_id=suite_id,
                    suite_sha256=suite_sha256,
                    policy_version=policy_version,
                )
            ]
            if related and not exact:
                stale_observed = True
            for row in exact:
                exact_evidence_seen = True
                qualification = str(row.get("qualification_status") or "")
                if qualification in {"FAILED", "UNRELIABLE"}:
                    adverse_statuses.add(qualification)
                    continue
                if qualification not in accepted:
                    continue
                if not status.available or not status.ready:
                    exact_but_unavailable = True
                    continue
                identity = RouteIdentity(
                    provider=status.provider,
                    model_id=capability.model,
                    capability_fingerprint=fingerprint,
                    reasoning_id=reasoning_id,
                    skill_id=skill_id,
                    skill_sha256=skill_sha256,
                    suite_id=suite_id,
                    suite_sha256=suite_sha256,
                    policy_version=policy_version,
                )
                route = SkillRoute(
                    identity=identity,
                    availability="AVAILABLE",
                    qualification="QUALIFIED",
                    routing_mode="AUTOMATIC",
                    evidence_sha256=str(row.get("evidence_sha256") or ""),
                    selection_mode="EXACT_SKILL_QUALIFICATION",
                    routing_basis_sha256=None,
                    provider_runtime_version=status.version,
                    model_identity_strength=capability.identity_strength,
                    cost_class=str(row.get("cost_class") or capability.cost_class or "UNKNOWN"),
                )
                score = float(row.get("semantic_score") or 0.0)
                material_score = score if bool(row.get("semantic_score_material")) else 0.0
                cost_rank = _COST_RANK.get(route.cost_class.upper(), _COST_RANK["UNKNOWN"])
                provider_rank = (
                    preferred_providers.index(status.provider)
                    if status.provider in preferred_providers
                    else len(preferred_providers)
                )
                provider_models = [str(value) for value in preferred_models.get(status.provider, [])]
                model_rank = (
                    provider_models.index(capability.model)
                    if capability.model in provider_models
                    else len(provider_models)
                )
                candidates.append(
                    (
                        (
                            cost_rank,
                            native_index,
                            -material_score,
                            provider_rank,
                            model_rank,
                            identity.route_id,
                        ),
                        route,
                    )
                )

    candidates.sort(key=lambda item: item[0])
    catalog_providers = {status.provider for status in statuses if status.model_capabilities}
    catalog_unavailable = bool(evidence) and not any(
        str(row.get("provider") or "") in catalog_providers for row in evidence
    )
    if evidence and not exact_evidence_seen and not catalog_unavailable:
        stale_observed = True
    return CandidateRouteState(
        routes=tuple(route for _rank, route in candidates),
        exact_but_unavailable=exact_but_unavailable,
        stale_observed=stale_observed,
        adverse_statuses=frozenset(adverse_statuses),
        evidence_present=bool(evidence),
        catalog_unavailable=catalog_unavailable,
    )


def _raise_unresolved_skill_route(
    skill_id: str,
    *,
    exact_but_unavailable: bool,
    stale_observed: bool,
    adverse_statuses: frozenset[str] = frozenset(),
    catalog_unavailable: bool = False,
) -> None:
    """Raise the most specific fail-closed route resolution error."""
    if catalog_unavailable:
        raise ValidationError(
            f"No model catalog is available for the provider qualified for {skill_id}",
            code="LLM_PROVIDER_NOT_READY",
            next_action=(
                "Check that the provider is installed and signed in (SAGE Setup / system "
                "configuration), then continue the Run."
            ),
        )
    if exact_but_unavailable:
        raise ValidationError(
            f"Qualified route for {skill_id} is not currently available",
            code="PROVIDER_ROUTE_UNAVAILABLE",
        )
    if "FAILED" in adverse_statuses:
        raise ValidationError(
            f"Current qualification evidence failed for {skill_id}",
            code="MODEL_QUALIFICATION_FAILED",
        )
    if "UNRELIABLE" in adverse_statuses:
        raise ValidationError(
            f"Current qualification evidence is unreliable for {skill_id}",
            code="MODEL_QUALIFICATION_UNRELIABLE",
        )
    if stale_observed:
        raise ValidationError(
            f"Qualification evidence for {skill_id} does not match current route identity",
            code="SKILL_ROUTE_EVIDENCE_STALE",
        )
    raise ValidationError(
        f"No enabled, available route is qualified for {skill_id}",
        code="NO_QUALIFIED_SKILL_ROUTE",
    )


def qualified_skill_routes(
    root: Path,
    skill_id: str,
    statuses: Sequence[ProviderStatus],
    *,
    evidence_repository: QualificationEvidenceRepository | None = None,
) -> tuple[SkillRoute, ...]:
    """Return every available qualified route in deterministic recommendation order."""
    state = _candidate_skill_routes(
        root,
        skill_id,
        statuses,
        evidence_repository=evidence_repository,
    )
    if not state.routes:
        _raise_unresolved_skill_route(
            skill_id,
            exact_but_unavailable=state.exact_but_unavailable,
            stale_observed=state.stale_observed,
            adverse_statuses=state.adverse_statuses,
            catalog_unavailable=state.catalog_unavailable,
        )
    return tuple(
        replace(route, qualification="RECOMMENDED" if index == 0 else "QUALIFIED")
        for index, route in enumerate(state.routes)
    )


def provisional_override_path(root: Path) -> Path:
    """Return the separate Operator-owned no-data default override path."""
    return storage_layout(root).config_root / "model-provisional-override.json"


def _provisional_receipt_root(root: Path) -> Path:
    """Return the immutable local audit-receipt directory for no-data default changes."""
    return storage_layout(root).state_root / "model-provisional-overrides"


def _provisional_selection(value: Mapping[str, Any]) -> dict[str, str]:
    """Normalize and validate one provider/model/reasoning no-data default selection."""
    required = ("provider", "model_id", "reasoning_id")
    result = {field: str(value.get(field) or "").strip() for field in required}
    missing = [field for field, item in result.items() if not item]
    if missing:
        raise ConfigurationError(
            "Provisional default selection is missing: " + ", ".join(missing),
            code="ROUTING_OVERRIDE_INVALID",
        )
    return result


def load_provisional_override(root: Path) -> dict[str, Any] | None:
    """Load and validate the Operator's pinned no-data default when present."""
    path = provisional_override_path(root)
    if not path.is_file():
        return None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigurationError(
            f"Invalid model provisional override: {path}: {exc}",
            code="ROUTING_OVERRIDE_INVALID",
        ) from exc
    if not isinstance(value, dict) or value.get("schema_version") != "1.0":
        raise ConfigurationError(
            "Model provisional override must use schema_version 1.0",
            code="ROUTING_OVERRIDE_INVALID",
        )
    if value.get("routing_mode") != "PROVISIONAL_OVERRIDE":
        raise ConfigurationError(
            "Model provisional override routing_mode must be PROVISIONAL_OVERRIDE",
            code="ROUTING_OVERRIDE_INVALID",
        )
    value["selection"] = _provisional_selection(value.get("selection") or {})
    return value


def _live_provisional_candidate(
    statuses: Sequence[ProviderStatus],
    selection: Mapping[str, str],
    prohibited_by_provider: Mapping[str, Any],
) -> tuple[ProviderStatus, ModelCapability, str] | None:
    """Return the live capability matching one pinned no-data selection, or None."""
    prohibited = {str(value) for value in prohibited_by_provider.get(selection["provider"], [])}
    if selection["reasoning_id"] in prohibited:
        return None
    for status, capability, fingerprint in _capability_rows(statuses):
        if not status.available or not status.ready or capability.hidden:
            continue
        if status.provider != selection["provider"] or capability.model != selection["model_id"]:
            continue
        native_reasoning = capability.reasoning_efforts or ("provider-default",)
        if selection["reasoning_id"] not in native_reasoning:
            continue
        return status, capability, fingerprint
    return None


def set_provisional_override(
    root: Path,
    *,
    selection: Mapping[str, Any],
    statuses: Sequence[ProviderStatus],
) -> dict[str, Any]:
    """Pin the Operator's chosen live model/reasoning for the true no-data fallback state."""
    normalized = _provisional_selection(selection)
    policy = load_model_policy(root)
    prohibited_by_provider = policy["provisional_routing"]["prohibited_reasoning_by_provider"]
    if _live_provisional_candidate(statuses, normalized, prohibited_by_provider) is None:
        raise ValidationError(
            "Selected model/reasoning is not currently available from the provider",
            code="PROVISIONAL_OVERRIDE_NOT_AVAILABLE",
        )
    previous = load_provisional_override(root)
    now = datetime.now(timezone.utc)
    created_utc = now.isoformat(timespec="microseconds").replace("+00:00", "Z")
    payload = {
        "schema_version": "1.0",
        "routing_mode": "PROVISIONAL_OVERRIDE",
        "selection": normalized,
        "created_utc": created_utc,
    }
    path = provisional_override_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(path, payload)
    receipt_root = _provisional_receipt_root(root)
    receipt_root.mkdir(parents=True, exist_ok=True)
    receipt = {
        "schema_version": "1.0",
        "action": "CHANGE" if previous else "ENABLE",
        "previous_mode": "PROVISIONAL_OVERRIDE" if previous else "PROVISIONAL_PROVIDER_DEFAULT",
        "routing_mode": "PROVISIONAL_OVERRIDE",
        "selection": normalized,
        "created_utc": created_utc,
    }
    digest = hashlib.sha256(
        json.dumps(receipt, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()[:12]
    stamp = now.strftime("%Y%m%dT%H%M%S%fZ")
    receipt_path = receipt_root / f"{stamp}-{str(receipt['action']).lower()}-{digest}.json"
    atomic_write_json(receipt_path, receipt)
    return {**payload, "override_path": str(path), "receipt_path": str(receipt_path)}


def clear_provisional_override(root: Path) -> dict[str, Any]:
    """Restore the release-governed no-data default while retaining an audit receipt."""
    previous = load_provisional_override(root)
    path = provisional_override_path(root)
    path.unlink(missing_ok=True)
    now = datetime.now(timezone.utc)
    created_utc = now.isoformat(timespec="microseconds").replace("+00:00", "Z")
    receipt_root = _provisional_receipt_root(root)
    receipt_root.mkdir(parents=True, exist_ok=True)
    receipt = {
        "schema_version": "1.0",
        "action": "CLEAR",
        "previous_mode": "PROVISIONAL_OVERRIDE" if previous else "PROVISIONAL_PROVIDER_DEFAULT",
        "routing_mode": "PROVISIONAL_PROVIDER_DEFAULT",
        "selection": previous.get("selection") if previous else None,
        "created_utc": created_utc,
    }
    digest = hashlib.sha256(
        json.dumps(receipt, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()[:12]
    stamp = now.strftime("%Y%m%dT%H%M%S%fZ")
    receipt_path = receipt_root / f"{stamp}-clear-{digest}.json"
    atomic_write_json(receipt_path, receipt)
    return {
        "routing_mode": "PROVISIONAL_PROVIDER_DEFAULT",
        "override_path": str(path),
        "receipt_path": str(receipt_path),
    }


def provisional_override_status(root: Path) -> dict[str, Any]:
    """Return the local no-data default override state without probing a provider."""
    override = load_provisional_override(root)
    if override is None:
        return {"routing_mode": "PROVISIONAL_PROVIDER_DEFAULT", "override": None}
    return {"routing_mode": "PROVISIONAL_OVERRIDE", "override": override}


def _provisional_skill_route(
    root: Path,
    skill_id: str,
    statuses: Sequence[ProviderStatus],
) -> SkillRoute:
    """Return the Operator's pinned no-data default, or one deterministic Medium route."""
    skill_sha256, policy, route_policy = _skill_identity(root, skill_id)
    provisional = policy["provisional_routing"]
    preferred_providers = [
        str(value) for value in (policy.get("release_preference") or {}).get("providers", [])
    ]
    preferred_models_by_provider = (policy.get("release_preference") or {}).get("models") or {}
    defaults = provisional["default_reasoning_by_provider"]
    prohibited_by_provider = provisional["prohibited_reasoning_by_provider"]
    candidates: list[tuple[tuple[Any, ...], SkillRoute]] = []
    routing_basis_sha256 = _canonical_sha256(
        {
            "qualification_policy_version": policy["qualification_policy_version"],
            "provisional_routing": provisional,
        }
    )

    override = load_provisional_override(root)
    live = None
    if override is not None:
        selection = override["selection"]
        # Run stop policy P5: an Operator no-data default that is gone falls back to automatic routing
        # (the receipt's selection mode says so, and the Run notes the repair) instead of stopping.
        live = _live_provisional_candidate(statuses, selection, prohibited_by_provider)
    if override is not None and live is not None:
        status, capability, fingerprint = live
        identity = RouteIdentity(
            provider=status.provider,
            model_id=capability.model,
            capability_fingerprint=fingerprint,
            reasoning_id=selection["reasoning_id"],
            skill_id=skill_id,
            skill_sha256=skill_sha256,
            suite_id=str(route_policy.get("suite_id") or ""),
            suite_sha256=str(route_policy.get("suite_sha256") or ""),
            policy_version=str(policy.get("qualification_policy_version") or ""),
        )
        return SkillRoute(
            identity=identity,
            availability="AVAILABLE",
            qualification=str(provisional["no_data_qualification_status"]),
            routing_mode="PROVISIONAL_OVERRIDE",
            evidence_sha256=None,
            selection_mode="USER_PROVISIONAL_OVERRIDE",
            routing_basis_sha256=routing_basis_sha256,
            provider_runtime_version=status.version,
            model_identity_strength=capability.identity_strength,
            cost_class=capability.cost_class,
        )

    for status, capability, fingerprint in _capability_rows(statuses):
        if not status.available or not status.ready or capability.hidden:
            continue
        provider_default = str(defaults.get(status.provider) or "").strip()
        if not provider_default:
            continue
        preferred_reasoning = provider_default
        selection_mode = "PROVISIONAL_PROVIDER_DEFAULT"
        native_reasoning = capability.reasoning_efforts or ("provider-default",)
        prohibited = {
            str(value) for value in prohibited_by_provider.get(status.provider, [])
        }
        if preferred_reasoning not in native_reasoning or preferred_reasoning in prohibited:
            continue
        identity = RouteIdentity(
            provider=status.provider,
            model_id=capability.model,
            capability_fingerprint=fingerprint,
            reasoning_id=preferred_reasoning,
            skill_id=skill_id,
            skill_sha256=skill_sha256,
            suite_id=str(route_policy.get("suite_id") or ""),
            suite_sha256=str(route_policy.get("suite_sha256") or ""),
            policy_version=str(policy.get("qualification_policy_version") or ""),
        )
        route = SkillRoute(
            identity=identity,
            availability="AVAILABLE",
            qualification=str(provisional["no_data_qualification_status"]),
            routing_mode="AUTOMATIC",
            evidence_sha256=None,
            selection_mode=selection_mode,
            routing_basis_sha256=routing_basis_sha256,
            provider_runtime_version=status.version,
            model_identity_strength=capability.identity_strength,
            cost_class=capability.cost_class,
        )
        provider_rank = (
            preferred_providers.index(status.provider)
            if status.provider in preferred_providers
            else len(preferred_providers)
        )
        preferred_models = [
            str(value) for value in preferred_models_by_provider.get(status.provider, [])
        ]
        model_rank = (
            preferred_models.index(capability.model)
            if capability.model in preferred_models
            else len(preferred_models)
        )
        candidates.append(((provider_rank, model_rank, capability.model, identity.route_id), route))

    if not candidates:
        raise ValidationError(
            f"No enabled, available provisional route exists for {skill_id}",
            code="NO_PROVISIONAL_SKILL_ROUTE",
        )
    candidates.sort(key=lambda item: item[0])
    return candidates[0][1]


# Run stop policy P4 (PO 2026-12-04): codes an Operator may Proceed past for the rest of one Run. The Run
# then runs on the provisional route, whose qualification (PROVISIONAL_UNQUALIFIED) labels every receipt.
UNQUALIFIED_ROUTE_CONSENT_CODES = frozenset({
    "MODEL_QUALIFICATION_FAILED",
    "MODEL_QUALIFICATION_UNRELIABLE",
    "SKILL_ROUTE_EVIDENCE_STALE",
    "NO_QUALIFIED_SKILL_ROUTE",
    # An active global override that is not qualified for the Skill: Proceed runs the Operator's own
    # override route (never another one), labeled PROVISIONAL_UNQUALIFIED.
    "GLOBAL_OVERRIDE_NOT_QUALIFIED_FOR_SKILL",
})


def unqualified_selection_route(
    root: Path,
    skill_id: str,
    statuses: Sequence[ProviderStatus],
    selection: Mapping[str, str],
    *,
    routing_mode: str,
    selection_mode: str,
) -> SkillRoute | None:
    """Return the exact selected route, labeled PROVISIONAL_UNQUALIFIED, or None when it is not live.

    Used only after the Operator chose Proceed on a P4 stop (Run stop policy): the selected provider, model,
    capability fingerprint and reasoning must all still match a live, ready capability, so nothing is
    substituted for the Operator's choice.
    """
    skill_sha256, policy, route_policy = _skill_identity(root, skill_id)
    provisional = policy["provisional_routing"]
    live = _live_provisional_candidate(statuses, selection, provisional["prohibited_reasoning_by_provider"])
    if live is None:
        return None
    status, capability, fingerprint = live
    if fingerprint != selection.get("capability_fingerprint"):
        return None
    identity = RouteIdentity(
        provider=status.provider,
        model_id=capability.model,
        capability_fingerprint=fingerprint,
        reasoning_id=selection["reasoning_id"],
        skill_id=skill_id,
        skill_sha256=skill_sha256,
        suite_id=str(route_policy.get("suite_id") or ""),
        suite_sha256=str(route_policy.get("suite_sha256") or ""),
        policy_version=str(policy.get("qualification_policy_version") or ""),
    )
    return SkillRoute(
        identity=identity,
        availability="AVAILABLE",
        qualification=str(provisional["no_data_qualification_status"]),
        routing_mode=routing_mode,
        evidence_sha256=None,
        selection_mode=selection_mode,
        routing_basis_sha256=_canonical_sha256(
            {
                "qualification_policy_version": policy["qualification_policy_version"],
                "provisional_routing": provisional,
            }
        ),
        provider_runtime_version=status.version,
        model_identity_strength=capability.identity_strength,
        cost_class=capability.cost_class,
    )


def resolve_skill_route(
    root: Path,
    skill_id: str,
    statuses: Sequence[ProviderStatus],
    *,
    evidence_repository: QualificationEvidenceRepository | None = None,
    accept_unqualified: bool = False,
) -> SkillRoute:
    """Resolve current qualification data first, then true no-data Medium fallback.

    With ``accept_unqualified`` (the Operator chose Proceed on a P4 route stop for this Run), failed,
    unreliable, stale or non-executable evidence resolves to the provisional route instead of stopping.
    An unavailable provider or catalog still stops: that is an external problem.
    """
    state = _candidate_skill_routes(
        root,
        skill_id,
        statuses,
        evidence_repository=evidence_repository,
    )
    if state.routes:
        return replace(state.routes[0], qualification="RECOMMENDED")
    if state.exact_but_unavailable or state.adverse_statuses or state.stale_observed or state.catalog_unavailable:
        try:
            _raise_unresolved_skill_route(
                skill_id,
                exact_but_unavailable=state.exact_but_unavailable,
                stale_observed=state.stale_observed,
                adverse_statuses=state.adverse_statuses,
                catalog_unavailable=state.catalog_unavailable,
            )
        except ValidationError as exc:
            if not (accept_unqualified and exc.code in UNQUALIFIED_ROUTE_CONSENT_CODES):
                raise
            return _provisional_skill_route(root, skill_id, statuses)
    if state.evidence_present:
        if accept_unqualified:
            return _provisional_skill_route(root, skill_id, statuses)
        raise ValidationError(
            f"Qualification evidence for {skill_id} is not executable",
            code="NO_QUALIFIED_SKILL_ROUTE",
        )
    return _provisional_skill_route(root, skill_id, statuses)


def resolve_specific_skill_route(
    root: Path,
    skill_id: str,
    statuses: Sequence[ProviderStatus],
    *,
    provider: str,
    model_id: str,
    capability_fingerprint_value: str,
    reasoning_id: str,
    evidence_repository: QualificationEvidenceRepository | None = None,
) -> SkillRoute:
    """Resolve one exact qualified route selection without substituting another candidate."""
    routes = qualified_skill_routes(
        root,
        skill_id,
        statuses,
        evidence_repository=evidence_repository,
    )
    for route in routes:
        identity = route.identity
        if (
            identity.provider == provider
            and identity.model_id == model_id
            and identity.capability_fingerprint == capability_fingerprint_value
            and identity.reasoning_id == reasoning_id
        ):
            return route
    raise ValidationError(
        f"Selected route is not qualified for {skill_id}",
        code="NO_QUALIFIED_SKILL_ROUTE",
    )
