"""Governed Codex calls switch off web search and the Codex features SAGE never uses."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from sage.errors import ValidationError
from sage.executors.base import ModelCapability, ProviderRequest, ProviderStatus, ReasoningEffortOption
from sage.executors.codex_cli import CodexCLIExecutor

# Rows shaped like `codex features list` from Codex CLI 0.172.0; the stage may contain spaces.
_FEATURES_LIST = "\n".join(
    [
        "apps                                     stable             true",
        "code_mode_host                           stable             true",
        "multi_agent                              deprecated         true",
        "shell_tool                               stable             true",
        "standalone_web_search                    under development  false",
        "",
    ]
)


def _completed(args: list[str], returncode: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    """Return one scripted CLI result."""
    return subprocess.CompletedProcess(args, returncode, stdout=stdout, stderr=stderr)


def _executor(monkeypatch, features: subprocess.CompletedProcess[str] | None = None) -> CodexCLIExecutor:
    """Return a signed-in Codex executor whose `features list` output is scripted."""
    executor = CodexCLIExecutor(command="codex")

    def fake_run(args, **_kwargs):
        """Answer the version and feature probes without starting Codex."""
        if args == ["--version"]:
            return _completed(args, stdout="codex-cli 0.172.0")
        if args == ["features", "list"]:
            return features if features is not None else _completed(args, stdout=_FEATURES_LIST)
        raise AssertionError(f"unexpected Codex call: {args}")

    monkeypatch.setattr(executor, "_run", fake_run)
    monkeypatch.setattr(
        executor,
        "quick_status",
        lambda **_kwargs: ProviderStatus(
            provider="codex", available=True, ready=True, auth_mode="CHATGPT", version="codex-cli 0.172.0"
        ),
    )
    return executor


def _catalog() -> tuple[str, str, tuple[ModelCapability, ...]]:
    """Return one live-looking ChatGPT catalog row."""
    return (
        "CHATGPT",
        "business",
        (
            ModelCapability(
                id="gpt-5.6-sol",
                model="gpt-5.6-sol",
                display_name="GPT-5.6 Sol",
                supported_reasoning_efforts=(ReasoningEffortOption("medium"),),
                default_reasoning_effort="medium",
                is_default=True,
            ),
        ),
    )


def test_feature_probe_keeps_only_listed_sage_switches_in_policy_order(monkeypatch) -> None:
    """Only names the installed CLI lists are passed: Codex exits on an unknown feature name."""
    executor = _executor(monkeypatch)
    assert executor.governed_feature_disables() == ("shell_tool", "apps", "multi_agent")


def test_status_carries_the_switches_and_names_the_unlisted_ones(monkeypatch) -> None:
    """A ready snapshot carries the verified switches into prevalidated execution."""
    executor = _executor(monkeypatch)
    monkeypatch.setattr(executor, "query_catalog", _catalog)
    status = executor.status(model="gpt-5.6-sol", reasoning_effort="medium")
    assert status.ready
    assert status.governed_disabled_features == ("shell_tool", "apps", "multi_agent")
    assert "web_search_disabled" in status.capabilities
    assert "does not list" in status.diagnostic and "image_generation" in status.diagnostic


@pytest.mark.parametrize(
    "features",
    (
        _completed(["features", "list"], returncode=2, stderr="error: unrecognized subcommand 'features'"),
        _completed(["features", "list"], stdout="code_mode_host   stable   true\n"),
    ),
    ids=("cli-cannot-list-features", "cli-lists-no-sage-switch"),
)
def test_status_is_not_ready_when_codex_cannot_be_sealed(monkeypatch, features) -> None:
    """An older or renamed Codex CLI stops before any task runs, with an update instruction."""
    executor = _executor(monkeypatch, features)
    monkeypatch.setattr(
        executor, "query_catalog", lambda: (_ for _ in ()).throw(AssertionError("catalog must not be queried"))
    )
    status = executor.status()
    assert not status.ready
    assert status.governed_disabled_features == ()
    assert "Update the Codex CLI" in status.diagnostic


def _ready_status(features: tuple[str, ...]) -> ProviderStatus:
    """Return a prevalidated snapshot with the given verified switches."""
    _auth, plan, models = _catalog()
    return ProviderStatus(
        provider="codex",
        available=True,
        ready=True,
        auth_mode="CHATGPT",
        version="codex-cli 0.172.0",
        selected_model="gpt-5.6-sol",
        model_capabilities=models,
        account_plan_type=plan,
        governed_disabled_features=features,
    )


def test_governed_exec_switches_off_web_and_listed_features_before_exec(monkeypatch) -> None:
    """The switches are global Codex options, so they must precede the `exec` subcommand."""
    executor = CodexCLIExecutor(command="codex")
    seen: list[list[str]] = []

    def fake_run(args, **_kwargs):
        """Record the argv and write the schema-constrained answer."""
        seen.append(list(args))
        Path(args[args.index("--output-last-message") + 1]).write_text('{"ok":true}', encoding="utf-8")
        return _completed(args)

    monkeypatch.setattr(executor, "_run_governed", fake_run)
    response = executor.execute_prevalidated(
        ProviderRequest(prompt="bounded prompt", schema={"type": "object"}, model="gpt-5.6-sol", reasoning_effort="medium"),
        _ready_status(("shell_tool", "apps")),
    )

    (args,) = seen
    exec_at = args.index("exec")
    assert args[:exec_at] == [
        "--config", 'model_reasoning_effort="medium"',
        "--config", 'web_search="disabled"',
        "--disable", "shell_tool",
        "--disable", "apps",
    ]
    assert sum(1 for token in args if token == "--disable") == 2
    assert response.metadata["web_search"] == "disabled"
    assert response.metadata["disabled_features"] == ["shell_tool", "apps"]


def test_governed_exec_refuses_a_snapshot_without_verified_switches(monkeypatch) -> None:
    """A status built without the feature probe cannot run Codex unsealed."""
    executor = CodexCLIExecutor(command="codex")
    monkeypatch.setattr(
        executor, "_run_governed", lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("must not run"))
    )
    with pytest.raises(ValidationError) as caught:
        executor.execute_prevalidated(
            ProviderRequest(prompt="bounded prompt", schema={"type": "object"}, model="gpt-5.6-sol"),
            _ready_status(()),
        )
    assert caught.value.code == "CODEX_MODEL_OR_AUTH_NOT_READY"


@pytest.mark.parametrize(
    ("schema", "enforced"),
    [
        ({"type": "object"}, False),
        ({"type": "object", "description": "free answer"}, False),
        ({"type": "object", "additionalProperties": False, "required": ["ok"], "properties": {"ok": {"type": "boolean"}}}, True),
    ],
)
def test_open_object_schema_runs_without_output_schema(monkeypatch, schema, enforced) -> None:
    """OpenAI rejects an object schema without properties, so an open one is not passed (SQS-1)."""
    executor = CodexCLIExecutor(command="codex")
    seen: list[list[str]] = []

    def fake_run(args, **_kwargs):
        """Record the argv and write the answer."""
        seen.append(list(args))
        Path(args[args.index("--output-last-message") + 1]).write_text('{"ok":true}', encoding="utf-8")
        return _completed(args)

    monkeypatch.setattr(executor, "_run_governed", fake_run)
    response = executor.execute_prevalidated(
        ProviderRequest(prompt="bounded prompt", schema=schema, model="gpt-5.6-sol"),
        _ready_status(("shell_tool",)),
    )
    (args,) = seen
    assert ("--output-schema" in args) is enforced
    assert response.content == '{"ok":true}'
    assert response.metadata["output_schema"] == ("ENFORCED" if enforced else "OPEN_OBJECT_NOT_ENFORCED")

