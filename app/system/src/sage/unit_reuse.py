"""Reuse of finished work by a replacement Run (Run stop policy, Proceed family P1).

When the Operator proceeds past changed inputs, restarts a Run, or starts a new Run after a terminated one,
SAGE plans a replacement Run from the current inputs. Work whose sealed model input is unchanged reuses the
accepted result of the earlier Run instead of calling the model again; changed and unfinished work runs
normally. Mixed input versions never meet in one report, because the replacement Run plans everything from
the current inputs and only model calls are skipped.

RTC, STC and BIC units run through ``ReusingExecutor``: each provider phase of a unit (first pass, language
correction, BIC OL micro-checks) replays the earlier unit's response for that phase only while every request
so far is identical to the earlier one, and goes to the provider from the first request that differs. NCA
imports accepted batch checkpoints of the earlier Run's task whose phase payload, contracts and route are
identical (``numbers/hybrid.py``).

The match is exact: a phase fingerprint covers the whole prompt and output schema with only the Run and task
identifiers taken out, and the model route must be the same. A Run executed before this release has no
fingerprints in its receipts and offers nothing for reuse.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Mapping, Sequence

from .atomic import atomic_write_json
from .executors.base import ProviderResponse
from .hashing import sha256_bytes, sha256_file

REUSE_SOURCE_FILE = "reuse-source.json"
REUSE_SOURCE_SCHEMA = "1.0"
RECEIPT_RELATIVE = Path("validation") / "llm-execution-receipt.json"
SUBMISSION_RELATIVE = Path("validation") / "submission.json"
# Job tools whose Runs record a reuse source ("saw" is the legacy RTC/STC Job).
REUSE_WORKFLOWS = frozenset({"rtc", "stc", "saw", "bic", "nca"})
# Workflows whose governed tasks replay provider phases through ReusingExecutor.
PHASE_REPLAY_WORKFLOWS = frozenset({"rtc", "stc", "saw", "bic"})
# Submission states of a unit whose accepted result may be reused: RTC/STC finalized, BIC committed or staged.
FINISHED_UNIT_STATES = frozenset({"FINALIZED", "COMMITTED", "STAGED_VALIDATED", "STAGED_VALIDATED_WITH_CHALLENGES"})
_ID_TOKEN = "⟨ID⟩"
_DIGEST_TOKEN = "⟨SHA256⟩"
_DIGEST = re.compile(r"(?<![0-9a-fA-F])[0-9a-fA-F]{64}(?![0-9a-fA-F])")


def model_input_fingerprint(prompt: str, schema: Mapping[str, Any], *, identifiers: Sequence[str] = ()) -> str:
    """Return the sha256 of one sealed model request with Run-specific identifiers taken out.

    ``identifiers`` are the Run id and the task ids of the Run (``volatile_identifiers``); each is replaced by
    one fixed token, longest first. Every 64-hex digest is replaced too: digests are opaque to the model, the
    content they hash is itself in the prompt, and SAGE sets every output identity and hash from the current
    manifest, so a predecessor's manifest or submission hash (which embeds its Run id) never blocks reuse
    while any real change of evidence still changes the fingerprint.
    """
    text = prompt + "\n" + json.dumps(schema, ensure_ascii=False, sort_keys=True)
    for value in sorted({value for value in identifiers if value}, key=lambda value: (-len(value), value)):
        text = text.replace(value, _ID_TOKEN)
    text = _DIGEST.sub(_DIGEST_TOKEN, text)
    return sha256_bytes(text.encode("utf-8"))


def volatile_identifiers(manifest_path: Path, manifest: Mapping[str, Any]) -> tuple[str, ...]:
    """Return the identifiers that differ between two Runs of the same work: Run id and the Run's task ids."""
    values = {str(manifest.get("run_id") or ""), str(manifest.get("task_id") or "")}
    tasks_root = Path(manifest_path).parent.parent
    if tasks_root.name == "tasks" and tasks_root.is_dir():
        values.update(path.name for path in tasks_root.iterdir() if path.is_dir())
    return tuple(sorted(value for value in values if value))


def write_reuse_source(run_root: Path, *, source_run_id: str, reason: str) -> None:
    """Record in a new Run that its work may reuse finished work of an earlier Run of the same Job."""
    atomic_write_json(
        Path(run_root) / REUSE_SOURCE_FILE,
        {"schema_version": REUSE_SOURCE_SCHEMA, "source_run_id": source_run_id, "reason": reason},
    )


def reuse_source(run_root: Path) -> dict[str, Any] | None:
    """Return the reuse-source record of a Run, or None when its work always calls the model."""
    path = Path(run_root) / REUSE_SOURCE_FILE
    if not path.is_file():
        return None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(value, dict) or not str(value.get("source_run_id") or "").strip():
        return None
    return value


def reuse_source_root(run_root: Path) -> Path | None:
    """Return the directory of a Run's reuse source, or None when it has none or it is gone."""
    source = reuse_source(run_root)
    if source is None:
        return None
    source_root = Path(run_root).parent / str(source["source_run_id"])
    if source_root.resolve() == Path(run_root).resolve() or not source_root.is_dir():
        return None
    return source_root


def _finished_units(source_root: Path) -> list[tuple[Path, dict[str, Any]]]:
    """Return every finished unit of the source Run whose receipt carries a model-input fingerprint."""
    tasks_root = source_root / "tasks"
    if not tasks_root.is_dir():
        return []
    rows: list[tuple[Path, dict[str, Any]]] = []
    for task_root in sorted(path for path in tasks_root.iterdir() if path.is_dir()):
        try:
            submission = json.loads((task_root / SUBMISSION_RELATIVE).read_text(encoding="utf-8"))
            receipt = json.loads((task_root / RECEIPT_RELATIVE).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(submission, dict) or str(submission.get("status") or "").upper() not in FINISHED_UNIT_STATES:
            continue
        if isinstance(receipt, dict) and receipt.get("model_input_sha256"):
            rows.append((task_root, receipt))
    return rows


def _saved_phases(task_root: Path, receipt: Mapping[str, Any]) -> list[dict[str, str]] | None:
    """Return the verified (fingerprint, response) pairs of one finished unit, or None when any is unsound."""
    responses = receipt.get("provider_responses") or []
    fingerprints = receipt.get("phase_model_input_sha256") or [receipt.get("model_input_sha256")]
    if not isinstance(responses, list) or not responses or not isinstance(fingerprints, list):
        return None
    phases: list[dict[str, str]] = []
    # A receipt written before per-phase fingerprints existed pairs only its first phase.
    for fingerprint, row in zip(fingerprints, responses):
        if not isinstance(row, Mapping) or not isinstance(fingerprint, str) or not fingerprint:
            return None
        path = task_root / str(row.get("path") or "")
        if not path.is_file() or sha256_file(path) != row.get("sha256"):
            return None
        phases.append({"fingerprint": fingerprint, "content": path.read_text(encoding="utf-8")})
    return phases


def find_reusable_unit(run_root: Path, *, fingerprint: str, route_id: str) -> dict[str, Any] | None:
    """Return the finished unit of the source Run whose first request and route equal this unit's, or None.

    The result names the source Run and task, the receipt hash, and the saved provider phases in order.
    Anything unreadable or inconsistent means no reuse: the unit then calls the model.
    """
    source_root = reuse_source_root(run_root)
    if source_root is None:
        return None
    for task_root, receipt in _finished_units(source_root):
        if receipt.get("model_input_sha256") != fingerprint or receipt.get("route_id") != route_id:
            continue
        phases = _saved_phases(task_root, receipt)
        if not phases:
            continue
        return {
            "source_run_id": source_root.name,
            "source_task_id": str(receipt.get("task_id") or task_root.name),
            "source_receipt_sha256": sha256_file(task_root / RECEIPT_RELATIVE),
            "source_response_sha256": str(receipt.get("response_sha256") or ""),
            "phases": phases,
        }
    return None


def readdress_response(content: str, *, task_id: str) -> str:
    """Return a replayed provider response whose envelope, if it names a task, names the replacement task.

    Only the envelope task_id is the controller's; SAGE derives every other identity field from the
    replacement task's own manifest when it materializes the outputs. A response that is not a JSON object
    (or names no task) is returned unchanged, exactly as it was accepted before.
    """
    text = content.strip()
    if text.startswith("```"):
        # A fenced response is replayed as its JSON body; the parser accepts both forms.
        text = text.split("\n", 1)[1] if "\n" in text else ""
        text = text.rsplit("```", 1)[0].strip()
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        return content
    if not isinstance(value, dict) or "task_id" not in value:
        return content
    value["task_id"] = task_id
    return json.dumps(value, ensure_ascii=False)


class ReusingExecutor:
    """Provider executor that records each phase's fingerprint and replays unchanged phases of an earlier unit.

    Phase *n* is replayed only while every request up to *n* matches the earlier unit's requests exactly;
    from the first request that differs, this and every later phase go to the real provider. A replayed
    response carries ``{"reused": true}`` as its metadata and no usage, so token calibration ignores it.
    """

    def __init__(
        self,
        inner: Any,
        *,
        provider: str,
        task_id: str,
        identifiers: Sequence[str],
        source: Mapping[str, Any] | None = None,
    ) -> None:
        """Wrap the real executor for one unit; ``source`` is ``find_reusable_unit``'s result, if any."""
        self.inner = inner
        self.provider = provider
        self.task_id = task_id
        self.identifiers = tuple(identifiers)
        self.source = dict(source) if source else None
        self.fingerprints: list[str] = []
        self.replayed = 0
        self._diverged = self.source is None

    def status(self, **kwargs: Any) -> Any:
        """Delegate provider readiness to the real executor."""
        return self.inner.status(**kwargs)

    def _replay(self, request: Any) -> ProviderResponse | None:
        """Return the saved response for this request's phase, or None once requests have diverged."""
        fingerprint = model_input_fingerprint(request.prompt, request.schema, identifiers=self.identifiers)
        index = len(self.fingerprints)
        self.fingerprints.append(fingerprint)
        if self._diverged or self.source is None:
            return None
        phases = self.source["phases"]
        if index >= len(phases) or phases[index]["fingerprint"] != fingerprint:
            self._diverged = True
            return None
        self.replayed += 1
        return ProviderResponse(
            self.provider,
            request.model,
            readdress_response(phases[index]["content"], task_id=self.task_id),
            {"reused": True},
            request.reasoning_effort,
        )

    def execute(self, request: Any) -> Any:
        """Replay the unchanged phase or call the provider."""
        replayed = self._replay(request)
        return replayed if replayed is not None else self.inner.execute(request)

    def execute_prevalidated(self, request: Any, status: Any) -> Any:
        """Replay the unchanged phase or call the provider with its task-scoped readiness snapshot."""
        replayed = self._replay(request)
        if replayed is not None:
            return replayed
        execute_prevalidated = getattr(self.inner, "execute_prevalidated", None)
        if callable(execute_prevalidated):
            return execute_prevalidated(request, status)
        return self.inner.execute(request)

    def receipt_fields(self) -> dict[str, Any]:
        """Return the receipt fields that record per-phase fingerprints and any reuse."""
        fields: dict[str, Any] = {"phase_model_input_sha256": list(self.fingerprints), "reused_phases": self.replayed}
        if self.replayed and self.source is not None:
            fields["reused_from"] = {
                "run_id": self.source["source_run_id"],
                "task_id": self.source["source_task_id"],
                "receipt_sha256": self.source["source_receipt_sha256"],
                "response_sha256": self.source["source_response_sha256"],
            }
        return fields


def phase_reuse_stores(run_root: Path, store_factory: Any) -> tuple[Any, ...]:
    """Return NCA phase stores of the source Run's tasks, built by ``store_factory(task_root, fingerprint)``.

    Every task of the source Run with a readable manifest is offered; each checkpoint is still revalidated
    against the current Run's exact phase payload, contracts and route before it is imported.
    """
    source_root = reuse_source_root(run_root)
    if source_root is None or not (source_root / "tasks").is_dir():
        return ()
    stores: list[Any] = []
    for manifest_path in sorted((source_root / "tasks").glob("*/task-manifest.json")):
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            stores.append(store_factory(manifest_path.parent, str(manifest["task_fingerprint"])))
        except Exception:  # noqa: BLE001 - an unusable source task offers nothing; the work then runs.
            continue
    return tuple(stores)


def source_run_id(run_root: Path) -> str | None:
    """Return the reuse source Run id of a Run, or None."""
    source_root = reuse_source_root(run_root)
    return None if source_root is None else source_root.name


__all__: Sequence[str] = (
    "FINISHED_UNIT_STATES",
    "PHASE_REPLAY_WORKFLOWS",
    "REUSE_WORKFLOWS",
    "ReusingExecutor",
    "find_reusable_unit",
    "model_input_fingerprint",
    "phase_reuse_stores",
    "readdress_response",
    "reuse_source",
    "reuse_source_root",
    "source_run_id",
    "volatile_identifiers",
    "write_reuse_source",
)
