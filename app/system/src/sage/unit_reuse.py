"""Reuse of finished work units by a replacement Run (Run stop policy, Proceed family P1).

When the Operator proceeds past changed inputs, restarts a Run, or starts a new Run after a terminated one,
SAGE plans a replacement Run from the current inputs. Every unit whose sealed model input is unchanged
reuses the finished result of the earlier Run instead of calling the model again; changed and unfinished
units run normally. Mixed input versions never meet in one report, because the replacement Run plans
everything from the current inputs and only the model call is skipped.

The match is exact: the model-input fingerprint covers the whole prompt and output schema with only the
Run and task identifiers taken out, and the model route must be the same. A Run executed before this
release has no fingerprint in its receipts and offers nothing for reuse.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Mapping

from .atomic import atomic_write_json
from .hashing import sha256_bytes, sha256_file

REUSE_SOURCE_FILE = "reuse-source.json"
REUSE_SOURCE_SCHEMA = "1.0"
RECEIPT_RELATIVE = Path("validation") / "llm-execution-receipt.json"
SUBMISSION_RELATIVE = Path("validation") / "submission.json"
# Workflows (and Job tools; "saw" is the legacy RTC/STC Job) whose units are reused. BIC and NCA keep
# their own chains and are not covered yet.
REUSE_WORKFLOWS = frozenset({"rtc", "stc", "saw"})
_RUN_TOKEN = "⟨RUN⟩"
_TASK_TOKEN = "⟨TASK⟩"


def model_input_fingerprint(prompt: str, schema: Mapping[str, Any], *, task_id: str, run_id: str) -> str:
    """Return the sha256 of the sealed model input with this Run's and task's identifiers taken out."""
    text = prompt + "\n" + json.dumps(schema, ensure_ascii=False, sort_keys=True)
    # The task id contains the Run id in some layouts, so the longer identifier is replaced first.
    for value, token in sorted(((task_id, _TASK_TOKEN), (run_id, _RUN_TOKEN)), key=lambda row: -len(row[0])):
        if value:
            text = text.replace(value, token)
    return sha256_bytes(text.encode("utf-8"))


def write_reuse_source(run_root: Path, *, source_run_id: str, reason: str) -> None:
    """Record in a new Run that its units may reuse finished units of an earlier Run of the same Job."""
    atomic_write_json(
        Path(run_root) / REUSE_SOURCE_FILE,
        {"schema_version": REUSE_SOURCE_SCHEMA, "source_run_id": source_run_id, "reason": reason},
    )


def reuse_source(run_root: Path) -> dict[str, Any] | None:
    """Return the reuse-source record of a Run, or None when its units always call the model."""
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


def _finished_units(source_root: Path) -> list[tuple[Path, dict[str, Any]]]:
    """Return every finalized unit of the source Run whose receipt carries a model-input fingerprint."""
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
        if not isinstance(submission, dict) or str(submission.get("status") or "").upper() != "FINALIZED":
            continue
        if isinstance(receipt, dict) and receipt.get("model_input_sha256"):
            rows.append((task_root, receipt))
    return rows


def find_reusable_unit(run_root: Path, *, fingerprint: str, route_id: str) -> dict[str, Any] | None:
    """Return the finished unit of the source Run with the same model input and route, or None.

    The result names the source Run and task, the receipt hash, and the final provider response text that
    the replacement unit replays. Anything unreadable or inconsistent means no reuse: the unit then runs.
    """
    source = reuse_source(run_root)
    if source is None:
        return None
    source_run_id = str(source["source_run_id"])
    source_root = Path(run_root).parent / source_run_id
    if source_root.resolve() == Path(run_root).resolve() or not source_root.is_dir():
        return None
    for task_root, receipt in _finished_units(source_root):
        if receipt.get("model_input_sha256") != fingerprint or receipt.get("route_id") != route_id:
            continue
        responses = receipt.get("provider_responses") or []
        if not isinstance(responses, list) or not responses:
            continue
        last = responses[-1]
        response_path = task_root / str(last.get("path") or "")
        if not response_path.is_file() or sha256_file(response_path) != last.get("sha256"):
            continue
        if sha256_bytes(response_path.read_bytes()) != receipt.get("response_sha256"):
            continue
        return {
            "source_run_id": source_run_id,
            "source_task_id": str(receipt.get("task_id") or task_root.name),
            "source_receipt_sha256": sha256_file(task_root / RECEIPT_RELATIVE),
            "source_response_sha256": str(receipt.get("response_sha256")),
            "response": response_path.read_text(encoding="utf-8"),
            "receipt": receipt,
        }
    return None


def readdress_response(content: str, *, task_id: str) -> str:
    """Return a replayed provider response whose envelope names the replacement task.

    Only the envelope task_id is the controller's; SAGE derives every other identity field from the
    replacement task's own manifest when it materializes the outputs. Raises ValueError when the saved
    response is not a JSON object, so the caller runs the unit instead.
    """
    text = content.strip()
    if text.startswith("```"):
        # A fenced response is replayed as its JSON body; the parser accepts both forms.
        text = text.split("\n", 1)[1] if "\n" in text else ""
        text = text.rsplit("```", 1)[0].strip()
    value = json.loads(text)
    if not isinstance(value, dict):
        raise ValueError("replayed provider response is not a JSON object")
    value["task_id"] = task_id
    return json.dumps(value, ensure_ascii=False)
