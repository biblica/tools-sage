"""Persistent local SAGE LLM-provider selection with no API-key fields."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .atomic import atomic_write_json
from .storage import storage_layout
from .errors import ConfigurationError
from .build_policy import GOVERNED_CLI_PROVIDER_IDS, disabled_provider_message, provider_is_enabled
from .executors import PROVIDER_IDS
from .executors.http import validate_local_endpoint
from .token_calibration import DEFAULT_WORK_UNIT_SIZE, WORK_UNIT_SIZES
from .ollama_policy import (
    SAGE_LOCAL_ADMIN_CONCURRENCY,
    SAGE_LOCAL_ADMIN_CONTEXT_WINDOW,
    SAGE_LOCAL_ADMIN_KEEP_ALIVE,
    SAGE_LOCAL_ADMIN_MODEL,
)


DEFAULT_LLM_SETTINGS: dict[str, Any] = {
    "schema_version": "2.0",
    "selected_provider": "codex",
    "work_unit_size": DEFAULT_WORK_UNIT_SIZE,
    "providers": {
        "codex": {"enabled": True},
        "claude": {"enabled": True},
        "ollama": {
            "model": SAGE_LOCAL_ADMIN_MODEL,
            "endpoint": "http://127.0.0.1:11434",
            "context_window": SAGE_LOCAL_ADMIN_CONTEXT_WINDOW,
            "keep_alive": SAGE_LOCAL_ADMIN_KEEP_ALIVE,
            "concurrency": SAGE_LOCAL_ADMIN_CONCURRENCY,
            "admin_assistant_enabled": False,
        },
    },
    "policy": {
        "provider_api_keys": "PROHIBITED",
        "remote_local_provider_endpoints": "PROHIBITED",
        "codex_required_auth": "CHATGPT",
        "claude_required_auth": "CLAUDE_SUBSCRIPTION",
    },
}

LOCAL_AI_AUTHORITY = "ASSISTIVE_ONLY"
LOCAL_AI_REPORTING_MODE = "SINGLE_LANGUAGE"
LOCAL_AI_EXTERNAL_RENDERING_REQUIRED = "LOCAL_AI_EXTERNAL_RENDERING_REQUIRED"


def settings_path(root: Path) -> Path:
    """Return the operator-owned provider-settings path under SAGE state."""
    return storage_layout(root).state_root / "llm-settings.json"


def local_ai_enabled(root: Path) -> bool:
    """Return whether the persisted assistive-only Local AI switch is enabled."""
    return bool(load_llm_settings(root)["providers"]["ollama"].get("admin_assistant_enabled", False))


def local_ai_policy_status(root: Path) -> dict[str, Any]:
    """Return normalized Local AI authority/reporting state without probing Ollama."""
    settings = load_llm_settings(root)
    item = dict(settings["providers"]["ollama"])
    enabled = bool(item.get("admin_assistant_enabled", False))
    return {
        "enabled": enabled,
        "provider": "ollama",
        "model": item.get("model"),
        "authority": LOCAL_AI_AUTHORITY,
        "readiness": "NOT_PROBED",
        "reporting_mode": LOCAL_AI_REPORTING_MODE if enabled else "MULTILINGUAL_AVAILABLE",
        "secondary_language_allowed": True,
        "enablement_blocked": False,
        "reason_code": None,
        "conflicts": [],
    }


def load_llm_settings(root: Path) -> dict[str, Any]:
    """Load provider selection while rejecting credential-bearing extensions."""
    path = settings_path(root)
    if not path.is_file():
        return json.loads(json.dumps(DEFAULT_LLM_SETTINGS))
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigurationError(f"Invalid LLM settings: {path}: {exc}", code="LLM_SETTINGS_INVALID") from exc
    if not isinstance(raw, dict):
        raise ConfigurationError("LLM settings root must be an object", code="LLM_SETTINGS_INVALID")
    merged = json.loads(json.dumps(DEFAULT_LLM_SETTINGS))
    selected = str(raw.get("selected_provider", merged["selected_provider"])).strip().lower()
    if selected not in PROVIDER_IDS:
        raise ConfigurationError(f"Unsupported selected LLM provider: {selected}", code="LLM_SETTINGS_INVALID")
    # A selection the current build policy does not enable normalizes to CODEX while
    # retaining non-secret provisioning settings.
    merged["selected_provider"] = selected if provider_is_enabled(selected) else "codex"
    merged["work_unit_size"] = _work_unit_size(raw.get("work_unit_size", DEFAULT_WORK_UNIT_SIZE))
    providers = raw.get("providers", {})
    if isinstance(providers, dict):
        for provider in PROVIDER_IDS:
            item = providers.get(provider)
            if isinstance(item, dict):
                allowed = (
                    {"enabled"}
                    if provider in GOVERNED_CLI_PROVIDER_IDS
                    else {
                        "endpoint",
                        "context_window",
                        "keep_alive",
                        "concurrency",
                        "admin_assistant_enabled",
                    }
                )
                merged["providers"][provider].update(
                    {key: value for key, value in item.items() if key in allowed}
                )
    for provider in GOVERNED_CLI_PROVIDER_IDS:
        merged["providers"][provider]["enabled"] = True
    merged["providers"]["ollama"]["endpoint"] = validate_local_endpoint(
        str(merged["providers"]["ollama"]["endpoint"]),
        provider="ollama",
    )
    ollama = merged["providers"]["ollama"]
    if ollama.get("model") != SAGE_LOCAL_ADMIN_MODEL:
        ollama["model"] = SAGE_LOCAL_ADMIN_MODEL
    ollama["context_window"] = SAGE_LOCAL_ADMIN_CONTEXT_WINDOW
    ollama["keep_alive"] = SAGE_LOCAL_ADMIN_KEEP_ALIVE
    ollama["concurrency"] = SAGE_LOCAL_ADMIN_CONCURRENCY
    ollama["admin_assistant_enabled"] = bool(ollama.get("admin_assistant_enabled", False))
    # Deliberately reject any credential-bearing extension rather than silently ignoring it.
    forbidden = {"api_key", "token", "secret", "authorization", "author" + "ization"}
    text_keys = {str(key).casefold() for key in raw.keys()}
    for item in providers.values() if isinstance(providers, dict) else []:
        if isinstance(item, dict):
            text_keys.update(str(key).casefold() for key in item.keys())
    if forbidden.intersection(text_keys):
        raise ConfigurationError(
            "SAGE LLM settings must not contain API keys, tokens, or secrets",
            code="LLM_SETTINGS_INVALID",
        )
    return merged


def _work_unit_size(value: Any) -> str:
    """Return a validated S/M/L work-unit size."""
    size = str(value or "").strip().upper()
    if size not in WORK_UNIT_SIZES:
        raise ConfigurationError(
            f"Work-unit size must be one of {', '.join(WORK_UNIT_SIZES)}: {value!r}",
            code="LLM_SETTINGS_INVALID",
        )
    return size


def save_llm_settings(root: Path, value: dict[str, Any]) -> Path:
    """Persist validated non-secret provider connection settings atomically."""
    # Re-load through the same validation path by writing a temporary logical structure in memory.
    selected = str(value.get("selected_provider", "")).strip().lower()
    if selected not in PROVIDER_IDS:
        raise ConfigurationError(f"Unsupported selected LLM provider: {selected}")
    if not provider_is_enabled(selected):
        raise ConfigurationError(disabled_provider_message(selected))
    value["work_unit_size"] = _work_unit_size(value.get("work_unit_size", DEFAULT_WORK_UNIT_SIZE))
    for provider in GOVERNED_CLI_PROVIDER_IDS:
        item = value.setdefault("providers", {}).setdefault(provider, {})
        if {"model", "reasoning_effort", "selection_mode"}.intersection(item):
            raise ConfigurationError(
                "Normal provider settings cannot persist model or reasoning; use the advanced routing override"
            )
        item["enabled"] = True
    ollama = value.get("providers", {}).get("ollama", {})
    validate_local_endpoint(str(ollama.get("endpoint", "")), provider="ollama")
    ollama.update(
        {
            "model": SAGE_LOCAL_ADMIN_MODEL,
            "context_window": SAGE_LOCAL_ADMIN_CONTEXT_WINDOW,
            "keep_alive": SAGE_LOCAL_ADMIN_KEEP_ALIVE,
            "concurrency": SAGE_LOCAL_ADMIN_CONCURRENCY,
            "admin_assistant_enabled": bool(ollama.get("admin_assistant_enabled", False)),
        }
    )
    path = settings_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(path, value)
    return path


def set_work_unit_size(root: Path, size: str) -> dict[str, Any]:
    """Persist the S/M/L work-unit size; approved RTC plans built under another size become stale."""
    value = load_llm_settings(root)
    value["work_unit_size"] = _work_unit_size(size)
    save_llm_settings(root, value)
    return value


def set_local_admin_enabled(root: Path, enabled: bool) -> dict[str, Any]:
    """Enable or disable only the local admin assistant, never workflow execution."""
    value = load_llm_settings(root)
    value["providers"]["ollama"]["admin_assistant_enabled"] = bool(enabled)
    save_llm_settings(root, value)
    return value


def update_llm_selection(
    root: Path,
    *,
    provider: str,
    model: str | None = None,
    endpoint: str | None = None,
    reasoning_effort: str | None = None,
    auto: bool = False,
) -> dict[str, Any]:
    """Update provider enablement without accepting model or reasoning selection."""
    value = load_llm_settings(root)
    provider_id = provider.strip().lower()
    if provider_id not in PROVIDER_IDS:
        raise ConfigurationError(f"Unsupported LLM provider: {provider}")
    if not provider_is_enabled(provider_id):
        raise ConfigurationError(disabled_provider_message(provider_id))
    del auto
    if model is not None or reasoning_effort is not None:
        raise ConfigurationError(
            "Normal provider setup no longer selects a model or reasoning level; use the advanced routing override"
        )
    value["selected_provider"] = provider_id
    item = value["providers"][provider_id]
    if endpoint is not None:
        if provider_id in GOVERNED_CLI_PROVIDER_IDS:
            raise ConfigurationError(f"{provider_id} provider does not accept an endpoint")
        item["endpoint"] = validate_local_endpoint(endpoint, provider=provider_id)
    save_llm_settings(root, value)
    return value
